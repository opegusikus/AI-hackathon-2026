"""
OLE-3: a briefing-model failure must not destroy the ticket. When call_llm
raises, the call must still be closed (ended_at set), a degraded card must be
persisted with what is already known, and the ticket must reach the operator
board — on both the browser /api/call/{id}/end path and the Twilio path.

call_llm and guard.screen are faked; nothing here touches a paid endpoint.
"""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import analytics, briefing, guard, ledger, main, pipeline, telephony


def _boom(*_args, **_kwargs):
    raise ConnectionError("briefing model unreachable")


@pytest.fixture
def db(tmp_path, monkeypatch):
    ledger.init_db(tmp_path / "test.db")
    monkeypatch.setattr(guard, "screen", lambda *a, **k: ({"verdict": "ALLOW", "reason": "fake"}, None))
    yield


def _seed_call(channel="browser", call_id=None, *, name=None, phone=None):
    call_id = ledger.start_call(channel=channel, call_id=call_id)
    ledger.log_turn(call_id, 0, caller_text="明日の引越しの荷物が壊れていました", agent_text="担当者より折り返します")
    ledger.log_turn(call_id, 1, caller_text="至急お願いします", agent_text="承知しました", escalated=True)
    state = pipeline.init_state(call_id)
    state["slots"].update({"name": name, "phone": phone})
    return call_id


def _board_ids():
    board = analytics.operator_board()
    return {r["id"]: r for col in board.values() for r in col}


def _call_row(call_id):
    with ledger._connect() as con:
        return dict(con.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone())


def _brief_row(call_id):
    with ledger._connect() as con:
        row = con.execute("SELECT * FROM briefings WHERE call_id = ?", (call_id,)).fetchone()
        return dict(row) if row else None


def test_generate_degrades_and_closes_call_when_llm_fails(db, monkeypatch):
    monkeypatch.setattr(briefing, "call_llm", _boom)
    call_id = _seed_call(name="山田太郎", phone="090-1234-5678")

    brief = briefing.generate(call_id)

    assert brief["status"] == "degraded"
    assert brief["ai_failed"] is True
    assert brief["caller_name"] == "山田太郎"
    assert brief["callback_phone"] == "090-1234-5678"
    assert brief["urgency"] == "high"  # deterministic keyword check still applies
    assert "壊れていました" in brief["notes"] and "至急" in brief["notes"]

    call = _call_row(call_id)
    assert call["ended_at"] is not None
    assert call["outcome"] == "escalated"
    assert call["review_status"] == "new"

    stored = _brief_row(call_id)
    assert stored["ai_failed"] == 1
    assert stored["summary"] == brief["summary"]
    assert stored["callback_phone"] == "090-1234-5678"

    board = _board_ids()
    assert call_id in board
    assert board[call_id]["ai_failed"] == 1


def test_degraded_card_without_name_or_phone_is_not_archived(db, monkeypatch):
    monkeypatch.setattr(briefing, "call_llm", _boom)
    call_id = _seed_call()
    briefing.generate(call_id)
    assert _call_row(call_id)["review_status"] == "new"
    assert call_id in {r["id"] for r in analytics.operator_board()["new"]}


def test_end_call_runs_even_if_degraded_persist_also_fails(db, monkeypatch):
    monkeypatch.setattr(briefing, "call_llm", _boom)

    def _db_down(*_a, **_k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(ledger, "save_briefing", _db_down)
    call_id = _seed_call()
    with pytest.raises(RuntimeError):
        briefing.generate(call_id)
    assert _call_row(call_id)["ended_at"] is not None


def test_successful_briefing_is_not_flagged_ai_failed(db, monkeypatch):
    content = ('{"summary": "荷物破損の苦情", "caller_name": "山田", "callback_phone": null, '
               '"urgency": "high", "category": "苦情", "notes": null}')
    fake_resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
    monkeypatch.setattr(briefing, "call_llm", lambda *a, **k: (fake_resp, None))
    call_id = _seed_call()

    brief = briefing.generate(call_id)

    assert brief["status"] == "ok" and brief["ai_failed"] is False
    assert _brief_row(call_id)["ai_failed"] == 0
    assert _call_row(call_id)["category"] == "苦情"


def test_browser_end_endpoint_returns_degraded_card(db, monkeypatch):
    monkeypatch.setattr(briefing, "call_llm", _boom)
    call_id = _seed_call(phone="090-1234-5678")

    client = TestClient(main.app)  # no `with`: skip lifespan (pricing sync / warmup hit the network)
    r = client.post(f"/api/call/{call_id}/end")

    assert r.status_code == 200
    assert r.json()["status"] == "degraded"
    assert r.json()["ai_failed"] is True
    assert _call_row(call_id)["ended_at"] is not None
    assert call_id in _board_ids()


def test_twilio_hangup_after_reprompts_still_returns_twiml_and_ticket(db, monkeypatch):
    monkeypatch.setattr(briefing, "call_llm", _boom)
    monkeypatch.setattr(telephony, "_validate_twilio_request", lambda *_a, **_k: True)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.com")
    call_id = _seed_call(channel="phone", call_id="CA_test_ole3", phone="090-1234-5678")

    client = TestClient(main.app)
    r = None
    for _ in range(telephony.MAX_REPROMPTS + 1):
        r = client.post(f"/voice/turn?call_id={call_id}", data={"CallSid": call_id})
        assert r.status_code == 200

    assert "<Hangup" in r.text
    assert _call_row(call_id)["ended_at"] is not None
    assert _brief_row(call_id)["ai_failed"] == 1
    assert call_id in _board_ids()


def test_twilio_finish_call_swallows_unexpected_briefing_errors(db, monkeypatch):
    monkeypatch.setattr(briefing, "generate", _boom)
    telephony._finish_call("CA_whatever")  # must not raise mid-TwiML


def _fake_llm_returning(content):
    resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
    return lambda *a, **k: (resp, None)


@pytest.mark.parametrize("content", [
    None, "", "   ", "申し訳ありませんが要約できません", "{not json", "[1, 2]",
    '{"summary": null, "caller_name": null, "callback_phone": null}',
])
def test_empty_or_unparseable_answer_degrades_and_is_not_archived(db, monkeypatch, content):
    monkeypatch.setattr(briefing, "call_llm", _fake_llm_returning(content))
    call_id = _seed_call()  # no name/phone: a blank "ok" card would be auto-archived

    brief = briefing.generate(call_id)

    assert brief["status"] == "degraded" and brief["ai_failed"] is True
    assert brief["summary"]
    assert _brief_row(call_id)["ai_failed"] == 1
    assert _call_row(call_id)["review_status"] == "new"
    assert call_id in {r["id"] for r in analytics.operator_board()["new"]}
