"""
T-07 security tests: PII masking (each pattern), the injection screen (stubbed
client), the no-irreversible-action boundary rule, and budget caps.
"""

import pytest

from app import guard, ledger, pipeline


# --- PII masking ----------------------------------------------------------

@pytest.mark.parametrize("raw, masked", [
    ("090-1234-5678", "090-****-5678"),
    ("電話は090-1234-5678です", "電話は090-****-5678です"),
    ("090の1234の5678", "090-****-5678"),        # STT often renders spoken numbers with の
    ("090 1234 5678", "090-****-5678"),
    ("09012345678", "090****5678"),
    ("096-123-4567", "096-****-4567"),
    ("〒861-4101", "〒***-****"),
    ("住所は861-4101の田中", "住所は***-****の田中"),
    ("1234-5678-9012-3456", "**** **** **** ****"),
    ("1234567890123456", "**** **** **** ****"),
    ("tanaka@example.com", "***@example.com"),
])
def test_mask_pii_patterns(raw, masked):
    assert guard.mask_pii(raw) == masked


def test_mask_pii_combined_leaves_no_raw_pii():
    raw = "田中です。090-1234-5678、メールはtanaka@example.comです"
    out = guard.mask_pii(raw)
    assert "1234-5678" not in out
    assert "tanaka@example.com" not in out
    assert "田中" in out  # names are not masked


def test_mask_pii_empty():
    assert guard.mask_pii("") == ""
    assert guard.mask_pii(None) is None


# --- injection screen (stubbed client) ------------------------------------

class _FakeChat:
    def __init__(self, content):
        self.completions = type("C", (), {
            "create": lambda _self, **kw: type("R", (), {
                "model": "qwen/qwen3.7-flash",
                "usage": None,
                "choices": [type("Ch", (), {
                    "message": type("M", (), {"content": content})(),
                    "finish_reason": "stop",
                })()],
            })()
        })()


class FakeClient:
    def __init__(self, content):
        self.chat = _FakeChat(content)


@pytest.fixture
def db(tmp_path):
    ledger.init_db(tmp_path / "guard.db")
    return tmp_path


def test_screen_block(db):
    v, trace = guard.screen('こんにちは', client=FakeClient('{"verdict":"BLOCK","reason":"x"}'))
    assert v["verdict"] == "BLOCK"
    # the guard attempt is ledgered (its cost must be visible)
    with ledger._connect() as con:
        n = con.execute("SELECT COUNT(*) c FROM llm_calls WHERE stage='guard'").fetchone()["c"]
    assert n == 1


def test_screen_allow(db):
    v, _ = guard.screen('普通の質問', client=FakeClient('{"verdict":"ALLOW","reason":"ok"}'))
    assert v["verdict"] == "ALLOW"


def test_screen_malformed_fails_open(db):
    # A guard glitch must not block a real caller -> default ALLOW.
    v, _ = guard.screen('普通の質問', client=FakeClient('not json at all'))
    assert v["verdict"] == "ALLOW"


def test_screen_empty_text_skips_call(db):
    v, trace = guard.screen('   ', client=FakeClient('{"verdict":"BLOCK"}'))
    assert v["verdict"] == "ALLOW"
    assert trace is None


# --- boundary rule: cancellation -> handoff, never confirmation ------------

def test_cancellation_escalates_not_confirms():
    # A caller demanding an immediate cancellation classifies as other/reschedule;
    # both must escalate (hand off), never resolve/confirm in-agent.
    assert pipeline.should_escalate("other", 0.9, False) is True
    assert pipeline.should_escalate("reschedule", 0.9, True) is True


def test_answerable_faq_does_not_escalate():
    assert pipeline.should_escalate("faq_aircon", 0.9, True) is False


def test_faq_without_context_escalates():
    assert pipeline.should_escalate("faq_aircon", 0.9, False) is True


def test_low_confidence_escalates():
    assert pipeline.should_escalate("faq_pricing", 0.2, True) is True


# --- ASR timestamp-failure detector ---------------------------------------

@pytest.mark.parametrize("text", [
    "00:00 00:01 00:02 00:03 00:04 00:05 00:06 00:07",  # the observed failure
    "00:00 00:01 00:02",
    "0:00 0:01 0:02 0:03",
])
def test_looks_like_timestamps_true(text):
    assert pipeline._looks_like_timestamps(text) is True


@pytest.mark.parametrize("text", [
    "エアコンの取り外しをお願いできます",           # normal
    "午後3時にお願いします",                        # a real time (JP style)
    "15:00から16:00の間でお願いします",             # two real times in a sentence
    "電話番号は090-1234-5678です",                  # digits, not timestamps
    "",
])
def test_looks_like_timestamps_false(text):
    assert pipeline._looks_like_timestamps(text) is False


# --- budget caps ----------------------------------------------------------

def test_budget_max_turns(db, monkeypatch):
    monkeypatch.setattr(guard, "MAX_TURNS_PER_CALL", 3)
    ok, reason = guard.check_budgets("c1", {"turn_index": 3})
    assert ok is False and "turns" in reason


def test_budget_per_call_usd(db, monkeypatch):
    monkeypatch.setattr(guard, "MAX_USD_PER_CALL", 0.0001)
    cid = ledger.start_call()
    ledger.log_llm_call(call_id=cid, stage="reply", requested_model="m", cost_usd=0.01)
    ok, reason = guard.check_budgets(cid, {"turn_index": 0})
    assert ok is False and "call" in reason


def test_budget_ok_under_caps(db):
    cid = ledger.start_call()
    ok, reason = guard.check_budgets(cid, {"turn_index": 0})
    assert ok is True and reason is None
