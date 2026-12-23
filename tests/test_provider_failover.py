"""
OLE-2: a Google upstream outage must not kill a turn.

Every conversational stage (transcribe / intent / reply) has a primary on
Google; their fallbacks are on other providers. These tests run the REAL
call_llm() failover logic end to end through process_turn() against a fake
OpenAI client in which every `google/*` request raises a 503 — no network, no
API key, no paid endpoints.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from app import faq, guard, ledger, llm, pipeline


class Upstream503(Exception):
    status_code = 503


def _chat_response(model, content):
    usage = SimpleNamespace(prompt_tokens=100, completion_tokens=20,
                            completion_tokens_details=None, prompt_tokens_details=None)
    choice = SimpleNamespace(message=SimpleNamespace(content=content), finish_reason="stop")
    return SimpleNamespace(model=model, usage=usage, choices=[choice])


FAKE_TRANSCRIPT = "エアコンの取り外しもお願いできますか？"
FAKE_REPLY = "エアコンの取り外しも承っております。"


class FakeChat:
    def __init__(self, google_down, audio_reply=None):
        self.google_down = google_down
        self.audio_reply = audio_reply
        self.requests = []  # (model, kwargs) for every chat request

    def create(self, *, model, messages, **kw):
        self.requests.append((model, kw))
        if model.startswith("google/"):
            if self.google_down:
                raise Upstream503("The upstream provider is temporarily unavailable.")
            if isinstance(messages[0]["content"], list):        # transcribe
                return _chat_response(model, FAKE_TRANSCRIPT)
            if "発話分類API" in messages[0]["content"]:          # intent
                return _chat_response(model, json.dumps(
                    {"intent": "faq_aircon", "slots": {}, "wants_to_end": False,
                     "confidence": 0.9}))
            return _chat_response(model, FAKE_REPLY)            # reply
        if model == pipeline.TRANSCRIBE_FALLBACK:
            # The real gpt-audio-1.5 returns empty content without
            # modalities=["text"]; this pins the request shape that worked.
            if kw.get("modalities") != ["text"]:
                return _chat_response(model, "")
            assert messages[0] == {"role": "system",
                                   "content": pipeline.TRANSCRIBE_FALLBACK_INSTRUCTION}
            assert [p["type"] for p in messages[1]["content"]] == ["input_audio"]
            if self.audio_reply is not None:
                return _chat_response(model, self.audio_reply)
            return _chat_response(model, json.dumps({"transcript": FAKE_TRANSCRIPT},
                                                    ensure_ascii=False))
        if model == guard.GUARD_MODEL and messages[0]["content"] == guard._GUARD_SYSTEM:
            return _chat_response(model, '{"verdict": "ALLOW", "reason": ""}')
        if model == pipeline.INTENT_FALLBACK:
            return _chat_response(model, json.dumps(
                {"intent": "faq_aircon", "slots": {}, "wants_to_end": False,
                 "confidence": 0.9}))
        if model == pipeline.REPLY_FALLBACK:
            return _chat_response(model, FAKE_REPLY)
        raise AssertionError(f"unexpected model {model}")


class FakeSpeech:
    def create(self, *, model, **kw):
        return SimpleNamespace(model=model, usage=None, content=b"RIFFfakewav")


class FakeClient:
    def __init__(self, google_down, audio_reply=None):
        self.chat = SimpleNamespace(completions=FakeChat(google_down, audio_reply))
        self.audio = SimpleNamespace(speech=FakeSpeech())


@pytest.fixture
def env(tmp_path, monkeypatch):
    ledger.init_db(tmp_path / "failover.db")
    monkeypatch.setattr(faq, "_VECTORS", [])  # skip retrieve -> escalation reply path
    monkeypatch.setattr(llm, "MODEL_OVERRIDE", {})

    def make(google_down, audio_reply=None):
        client = FakeClient(google_down, audio_reply)
        monkeypatch.setattr(llm, "_client", client)
        return client
    return make


def _run_turn():
    call_id = ledger.start_call()
    pipeline.init_state(call_id)
    return call_id, asyncio.run(pipeline.process_turn(call_id, b"RIFFfakeaudio", "wav"))


def test_fallbacks_are_on_a_different_provider():
    def provider(m):
        return m.split("/", 1)[0]
    assert provider(pipeline.TRANSCRIBE_FALLBACK) != provider(pipeline.TRANSCRIBE_MODEL)
    assert provider(pipeline.INTENT_FALLBACK) != provider(pipeline.INTENT_MODEL)
    assert provider(pipeline.REPLY_FALLBACK) != provider(pipeline.REPLY_MODEL)


def test_turn_completes_with_every_google_model_down(env):
    client = env(google_down=True)
    call_id, result = _run_turn()

    assert result["intent"] == "faq_aircon"           # not "error"
    assert result["transcript"] == FAKE_TRANSCRIPT     # JSON wrapper undone
    assert result["reply_text"].startswith(FAKE_REPLY)
    assert result["reply_audio_b64"]

    served = {t["stage"]: t["model"] for t in result["trace"]}
    assert served["transcribe"] == pipeline.TRANSCRIBE_FALLBACK
    assert served["intent"] == pipeline.INTENT_FALLBACK
    assert served["reply"] == pipeline.REPLY_FALLBACK

    # Every Google model really was tried first and failed (ledgered as attempt 1).
    with ledger._connect() as con:
        rows = con.execute(
            "SELECT stage, requested_model, attempt, status FROM llm_calls "
            "WHERE call_id = ? AND requested_model LIKE 'google/%'", (call_id,)
        ).fetchall()
    failed = {(r["stage"], r["requested_model"]) for r in rows
              if r["attempt"] == 1 and r["status"] == 503}
    assert failed == {
        ("transcribe", pipeline.TRANSCRIBE_MODEL),
        ("intent", pipeline.INTENT_MODEL),
        ("reply", pipeline.REPLY_MODEL),
    }
    # The consecutive-failure counter did not move.
    assert pipeline.peek_state(call_id)["consecutive_failures"] == 0


def test_empty_audio_fallback_asks_to_repeat_instead_of_erroring(env):
    """gpt-audio is best-effort: an empty result must take the polite
    ask-to-repeat path, not count as a pipeline failure."""
    env(google_down=True, audio_reply="<|im_sep|>")
    call_id, result = _run_turn()
    assert result["intent"] == "unclear"
    assert result["reply_text"] == pipeline.ASR_RETRY_MESSAGE
    assert pipeline.peek_state(call_id)["consecutive_failures"] == 0


def test_fallback_kwargs_never_reach_the_google_primary(env):
    client = env(google_down=False)
    _call_id, result = _run_turn()

    assert result["intent"] == "faq_aircon"
    google_kwargs = [kw for m, kw in client.chat.completions.requests if m.startswith("google/")]
    assert google_kwargs  # primaries were used
    for kw in google_kwargs:
        assert "modalities" not in kw
        assert "reasoning_effort" not in kw
    served = {t["stage"]: t["model"] for t in result["trace"]}
    assert served["transcribe"] == pipeline.TRANSCRIBE_MODEL
    assert served["reply"] == pipeline.REPLY_MODEL


def test_call_llm_applies_fallback_kwargs_to_attempt_two_only(tmp_path):
    ledger.init_db(tmp_path / "kw.db")
    seen = []

    class Completions:
        def create(self, **kw):
            seen.append(kw)
            if len(seen) == 1:
                raise Upstream503("down")
            return _chat_response(kw["model"], "ok")

    client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
    _resp, trace = llm.call_llm(
        "transcribe", "google/gemini-2.5-flash", fallback_model="openai/gpt-audio-1.5",
        fallback_kwargs={"modalities": ["text"]}, client=client,
        messages=[{"role": "user", "content": "x"}], max_tokens=10,
    )
    assert trace["attempt"] == 2
    assert "modalities" not in seen[0]
    assert seen[1]["modalities"] == ["text"] and seen[1]["max_tokens"] == 10


def test_clean_transcript_strips_control_tokens_and_json_wrappers():
    assert pipeline._clean_transcript("<|im_sep|>もしもし") == "もしもし"
    assert pipeline._clean_transcript('{"transcript": "少々お待ちください。"}') == "少々お待ちください。"
    assert pipeline._clean_transcript('{"text": "a \\"b\\""}') == 'a "b"'
    assert pipeline._clean_transcript('{"お電話つながっておりますでしょうか。"}') == "お電話つながっておりますでしょうか。"
    assert pipeline._clean_transcript('{"お電話つながっておりますでしょうか。}') == "お電話つながっておりますでしょうか。"
    assert pipeline._clean_transcript("<|im_sep|>") == ""
    assert pipeline._clean_transcript(None) == ""
    assert pipeline._clean_transcript(" 午後3時 ") == "午後3時"


# --- the /api/call health gate during a rescued outage -----------------------
# The handlers are called directly (no TestClient) so this needs no httpx.

def _create_call():
    from app import main
    return asyncio.run(main.create_call())


def test_rescued_google_outage_keeps_api_call_accepting(env):
    """Every Google primary 503s on every turn, but the fallbacks rescue each
    one. Those failed attempts must stay in the ledger (cost honesty) without
    flipping the degraded gate, or new callers get turned away mid-outage."""
    from app import analytics, main
    env(google_down=True)
    call_ids = [_run_turn()[0] for _ in range(3)]  # 9 failed primary attempts

    with ledger._connect() as con:
        rows = con.execute(
            "SELECT rescued FROM llm_calls WHERE error IS NOT NULL AND call_id IN (?, ?, ?)",
            call_ids,
        ).fetchall()
    assert len(rows) == 9 and all(r["rescued"] == 1 for r in rows)

    assert analytics.recent_error_count(main.DEGRADED_WINDOW_MINUTES) == 0
    assert asyncio.run(main.health())["status"] == "ok"
    created = _create_call()
    assert isinstance(created, dict) and created["call_id"]


def test_unrescued_failures_still_trip_the_gate(tmp_path, monkeypatch):
    """When the fallbacks fail too, the turn really failed — those errors
    must still count and /api/call must refuse new callers."""
    from app import main
    ledger.init_db(tmp_path / "down.db")
    monkeypatch.setattr(faq, "_VECTORS", [])
    monkeypatch.setattr(llm, "MODEL_OVERRIDE", {})

    def down(**kw):
        raise Upstream503("everything is down")
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=down)),
                             audio=SimpleNamespace(speech=SimpleNamespace(create=down)))
    monkeypatch.setattr(llm, "_client", client)

    call_id, result = _run_turn()
    assert result["intent"] == "error"
    with ledger._connect() as con:
        assert con.execute("SELECT COUNT(*) AS n FROM llm_calls WHERE error IS NOT NULL "
                           "AND rescued = 1").fetchone()["n"] == 0

    created = _create_call()
    assert getattr(created, "status_code", None) == 503
