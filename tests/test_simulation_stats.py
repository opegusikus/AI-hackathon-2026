"""
OLE-4: AI-test runs (app/simulate.py) must not count as real calls.

A simulated run drives the real pipeline on a channel='simulation' call, so
every stage it touches lands in llm_calls. These tests run the real
simulate.run_scenario and the real llm.call_llm against a fake OpenAI client
(no network, no paid endpoints) and check that the cost dashboard and the
degraded-health gate see none of it, while simulation spend stays visible in
its own total.
"""

import asyncio
from types import SimpleNamespace

import pytest

from app import analytics, briefing, ledger, llm, pipeline, simulate

FAKE_COST = 0.001


class _FakeChat:
    def create(self, model, **kwargs):
        return SimpleNamespace(
            model=model,
            choices=[SimpleNamespace(
                message=SimpleNamespace(content="予約を変更したいです"),
                finish_reason="stop",
            )],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        )


class _FakeSpeech:
    def create(self, model, **kwargs):
        return SimpleNamespace(model=model, content=b"RIFF-fake-wav")


class _FakeClient:
    def __init__(self):
        self.chat = SimpleNamespace(completions=_FakeChat())
        self.audio = SimpleNamespace(speech=_FakeSpeech())


class _BrokenChat:
    def create(self, model, **kwargs):
        raise TimeoutError("fake upstream timeout")


@pytest.fixture
def db(tmp_path, monkeypatch):
    ledger.init_db(tmp_path / "test.db")
    monkeypatch.setattr(llm, "get_client", lambda: _FakeClient())
    monkeypatch.setattr(llm, "compute_cost", lambda *a, **k: FAKE_COST)
    return tmp_path / "test.db"


def _real_call_with_one_error():
    """A real (browser) call: one priced reply, one failed transcribe."""
    call_id = ledger.start_call(channel="browser")
    llm.call_llm("reply", "fake/model", call_id=call_id, turn_index=0,
                 messages=[{"role": "user", "content": "x"}])
    broken = SimpleNamespace(chat=SimpleNamespace(completions=_BrokenChat()))
    with pytest.raises(RuntimeError):
        llm.call_llm("transcribe", "fake/model", call_id=call_id, client=broken,
                     messages=[])
    ledger.recompute_call_totals(call_id)
    return call_id


def _run_failing_simulation(monkeypatch):
    """Run the real run_scenario; the faked pipeline turn makes a priced reply
    call AND a failed transcribe call on the simulation's call_id, as a
    broken sim run would."""

    async def fake_process_turn(call_id, audio, audio_format="wav"):
        llm.call_llm("reply", "fake/model", call_id=call_id, turn_index=0,
                     messages=[{"role": "user", "content": "x"}])
        broken = SimpleNamespace(chat=SimpleNamespace(completions=_BrokenChat()))
        try:
            llm.call_llm("transcribe", "fake/model", call_id=call_id,
                         client=broken, messages=[])
        except RuntimeError:
            pass
        ledger.recompute_call_totals(call_id)
        return {"reply_text": "承知しました", "transcript": "予約を変更したいです",
                "intent": "reschedule", "escalated": False, "ended": True}

    def fake_briefing(call_id):
        llm.call_llm("briefing", "fake/model", call_id=call_id,
                     messages=[{"role": "user", "content": "x"}])
        return {}

    monkeypatch.setattr(pipeline, "process_turn", fake_process_turn)
    monkeypatch.setattr(briefing, "generate", fake_briefing)
    return asyncio.run(simulate.run_scenario("freeform"))


def test_simulated_run_leaves_dashboard_and_error_count_unchanged(db, monkeypatch):
    _real_call_with_one_error()
    before = analytics.stats()
    errors_before = analytics.recent_error_count(minutes=5)
    assert before["totals"]["calls"] == 1
    assert errors_before == 1

    result = _run_failing_simulation(monkeypatch)

    # The sim really did write rows, including an error, for its own stages
    # and for pipeline stages on its call.
    with ledger._connect() as con:
        stages = {r["stage"] for r in con.execute(
            "SELECT stage FROM llm_calls WHERE call_id = ?", (result["call_id"],))}
    assert {"sim_customer", "sim_tts", "reply", "transcribe", "briefing"} <= stages

    after = analytics.stats()
    for key in ("totals", "per_call", "by_stage", "reasoning_waste"):
        assert after[key] == before[key], key
    assert analytics.recent_error_count(minutes=5) == errors_before


def test_simulation_cost_is_reported_separately(db, monkeypatch):
    _real_call_with_one_error()
    assert analytics.stats()["simulation"] == {"calls": 0, "usd": 0.0, "jpy": 0.0}

    _run_failing_simulation(monkeypatch)

    sim = analytics.stats()["simulation"]
    assert sim["calls"] == 1
    # sim_customer + sim_tts + reply + failed transcribe + briefing, each priced
    # at FAKE_COST by the fake (the failed attempt is logged and priced too).
    assert sim["usd"] == pytest.approx(5 * FAKE_COST)
    assert sim["jpy"] == round(sim["usd"] * ledger.JPY_RATE, 2)


def test_sim_tts_errors_without_a_call_id_do_not_trip_the_gate(db):
    ledger.log_llm_call(stage="sim_tts", requested_model="m", error="boom")
    ledger.log_llm_call(stage="sim_customer", requested_model="m", error="boom")
    assert analytics.recent_error_count(minutes=5) == 0


def test_real_stage_errors_on_a_simulation_call_do_not_trip_the_gate(db):
    sim_id = ledger.start_call(channel="simulation")
    real_id = ledger.start_call(channel="browser")
    ledger.log_llm_call(call_id=sim_id, stage="reply", requested_model="m", error="boom")
    ledger.log_llm_call(call_id=real_id, stage="reply", requested_model="m", error="boom")
    ledger.log_llm_call(call_id=None, stage="reply", requested_model="m", error="boom")
    assert analytics.recent_error_count(minutes=5) == 2


def test_date_range_applies_to_simulation_total(db):
    sim_id = ledger.start_call(channel="simulation")
    ledger.log_llm_call(call_id=sim_id, stage="reply", requested_model="m", cost_usd=0.5)
    assert analytics.stats()["simulation"]["usd"] == 0.5
    empty = analytics.stats(start="2000-01-01", end="2000-01-02")["simulation"]
    assert empty == {"calls": 0, "usd": 0.0, "jpy": 0.0}
