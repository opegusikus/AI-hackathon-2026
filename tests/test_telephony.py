"""
Tests for the pure/testable pieces of app/telephony.py (the Twilio Voice
adapter): TwiML construction, and Twilio request-signature validation.
No network, no real Twilio account — RequestValidator's signing algorithm
is deterministic given a shared secret, so a "genuinely signed" request can
be constructed locally with the same secret.
"""

import pytest
from twilio.request_validator import RequestValidator

from app import telephony


@pytest.fixture(autouse=True)
def base_url(monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.com")
    yield


# --- _closed_twiml -----------------------------------------------------------

def test_closed_twiml_plays_closed_wav_and_hangs_up():
    xml = telephony._closed_twiml()
    assert "<Play>https://example.com/audio/closed.wav</Play>" in xml
    assert "<Hangup" in xml


# --- _incoming_twiml ----------------------------------------------------------

def test_incoming_twiml_plays_greetings_then_records():
    xml = telephony._incoming_twiml("CA123", ["https://example.com/announcements/a.wav"])
    assert "<Play>https://example.com/announcements/a.wav</Play>" in xml
    assert 'action="https://example.com/voice/turn?call_id=CA123"' in xml
    assert "<Record" in xml


def test_incoming_twiml_records_even_with_no_greetings():
    xml = telephony._incoming_twiml("CA123", [])
    assert "<Play>" not in xml
    assert "<Record" in xml


# --- _hold_twiml ---------------------------------------------------------------

def test_hold_twiml_says_hold_message_and_redirects_to_wait_attempt_1():
    xml = telephony._hold_twiml("CA123")
    assert telephony.HOLD_MESSAGE in xml
    assert "voice/turn/wait?call_id=CA123&amp;attempt=1" in xml


# --- _no_input_twiml (mirrors static/app.js's MAX_REPROMPTS re-prompt logic) --

def test_no_input_twiml_reprompts_and_records_when_under_threshold():
    xml = telephony._no_input_twiml("CA123", telephony.MAX_REPROMPTS)
    assert "<Play>https://example.com/audio/reprompt.wav</Play>" in xml
    assert "<Record" in xml
    assert "<Hangup" not in xml


def test_no_input_twiml_hangs_up_when_streak_exceeds_max_reprompts():
    xml = telephony._no_input_twiml("CA123", telephony.MAX_REPROMPTS + 1)
    assert "<Play>https://example.com/audio/reprompt.wav</Play>" in xml
    assert "<Hangup" in xml
    assert "<Record" not in xml


# --- _timeout_twiml -------------------------------------------------------------

def test_timeout_twiml_says_message_and_hangs_up():
    xml = telephony._timeout_twiml()
    assert telephony.TELEPHONY_TIMEOUT_MESSAGE in xml
    assert "<Hangup" in xml


# --- _poll_twiml (attempt is carried in the URL, not server-side state) -------

def test_poll_twiml_increments_attempt_in_redirect_url():
    xml = telephony._poll_twiml("CA123", 2)
    assert "attempt=3" in xml
    assert "<Pause" in xml


# --- _ready_result_twiml --------------------------------------------------------

def test_ready_result_twiml_plays_audio_and_records_when_not_ended():
    xml = telephony._ready_result_twiml(
        "CA123", {"audio_url": "https://example.com/voice_tmp/x.wav", "ended": False}, [],
    )
    assert "<Play>https://example.com/voice_tmp/x.wav</Play>" in xml
    assert "<Record" in xml
    assert "<Hangup" not in xml


def test_ready_result_twiml_falls_back_to_say_when_no_audio_url():
    """The audio-URL path can be empty if TTS itself was down (pipeline.py's
    own last-resort case) — Twilio's own TTS still works even when
    OrcaRouter is fully out."""
    xml = telephony._ready_result_twiml(
        "CA123", {"audio_url": None, "say_text": "申し訳ございません", "ended": False}, [],
    )
    assert "<Play>" not in xml
    assert "申し訳ございません" in xml
    assert "<Record" in xml


def test_ready_result_twiml_plays_closing_announcements_and_hangs_up_when_ended():
    xml = telephony._ready_result_twiml(
        "CA123", {"audio_url": "https://example.com/voice_tmp/x.wav", "ended": True},
        ["https://example.com/announcements/c.wav"],
    )
    assert "<Play>https://example.com/voice_tmp/x.wav</Play>" in xml
    assert "<Play>https://example.com/announcements/c.wav</Play>" in xml
    assert "<Hangup" in xml
    assert "<Record" not in xml


# --- _signing_url ----------------------------------------------------------------

def test_signing_url_without_query():
    assert telephony._signing_url("/voice/turn", "") == "https://example.com/voice/turn"


def test_signing_url_with_query():
    assert (telephony._signing_url("/voice/turn", "call_id=CA123")
            == "https://example.com/voice/turn?call_id=CA123")


# --- _validate_twilio_request ------------------------------------------------
# RequestValidator's signature is a deterministic HMAC over (url, sorted
# params) keyed by the auth token, so a "genuinely signed" request can be
# constructed locally with the same shared secret, without a live account.

class _FakeURL:
    def __init__(self, path, query=""):
        self.path = path
        self.query = query


class _FakeRequest:
    def __init__(self, path, query, signature):
        self.url = _FakeURL(path, query)
        self.headers = {"X-Twilio-Signature": signature} if signature else {}


def test_validate_twilio_request_rejects_when_no_auth_token_configured(monkeypatch):
    monkeypatch.delenv("TWILIO_AUTH_TOKEN", raising=False)
    req = _FakeRequest("/voice/turn", "call_id=CA123", "anything")
    assert not telephony._validate_twilio_request(req, {"CallSid": "CA123"})


def test_validate_twilio_request_accepts_correctly_signed_request(monkeypatch):
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "test-secret")
    form = {"CallSid": "CA123"}
    url = "https://example.com/voice/turn?call_id=CA123"
    signature = RequestValidator("test-secret").compute_signature(url, form)
    req = _FakeRequest("/voice/turn", "call_id=CA123", signature)
    assert telephony._validate_twilio_request(req, form)


def test_validate_twilio_request_rejects_tampered_signature(monkeypatch):
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "test-secret")
    form = {"CallSid": "CA123"}
    url = "https://example.com/voice/turn?call_id=CA123"
    signature = RequestValidator("test-secret").compute_signature(url, form)
    req = _FakeRequest("/voice/turn", "call_id=CA999", signature)  # different form/url than signed
    assert not telephony._validate_twilio_request(req, {"CallSid": "CA999"})


def test_validate_twilio_request_rejects_wrong_secret(monkeypatch):
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "test-secret")
    form = {"CallSid": "CA123"}
    url = "https://example.com/voice/turn?call_id=CA123"
    signature = RequestValidator("a-different-secret").compute_signature(url, form)
    req = _FakeRequest("/voice/turn", "call_id=CA123", signature)
    assert not telephony._validate_twilio_request(req, form)
