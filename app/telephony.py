"""
Twilio Voice adapter: bridges a real inbound phone call to the same
pipeline.process_turn() the browser demo drives. Twilio's own <Record> verb
does the caller-silence detection that static/js/app.js's client-side VAD does
for the browser, and static/{reprompt,closed}.wav / the announcement queues
are reused as-is — this module is call-control glue, not a second pipeline.

Twilio's webhook response budget is short (~15s), but one pipeline turn can
chain several sequential LLM calls, each already allowed up to
ORCAROUTER_TIMEOUT_S (25s, see app/llm.py). Answering the webhook
synchronously would intermittently blow past that budget, so /voice/turn
kicks off processing in the background and immediately returns a short
"please hold" + <Redirect> loop that polls until the result is ready (capped
at MAX_POLL_ATTEMPTS, so a stuck turn ends the call instead of looping
forever) — same never-leave-the-caller-hanging spirit as CONNECTING_MESSAGE
elsewhere in this project.

Known gap: if the caller simply hangs up while a turn is mid-flight, Twilio
has no obligation to hit any of these routes again, so that call's briefing
never gets generated. A statusCallback-driven reaper would close that gap;
out of scope for this pass.
"""

import asyncio
import base64
import os
from pathlib import Path

import requests
from fastapi import APIRouter, Request, Response
from twilio.request_validator import RequestValidator
from twilio.twiml.voice_response import VoiceResponse

from app import analytics, announcements, briefing, ledger, pipeline, settings

ROOT = Path(__file__).resolve().parents[1]
VOICE_TMP_DIR = ROOT / "static" / "voice_tmp"
VOICE_TMP_DIR.mkdir(parents=True, exist_ok=True)

router = APIRouter()

# Same gate POST /api/call uses (app/main.py) — a phone caller shouldn't be
# answered into a system that can't actually carry the conversation either.
DEGRADED_ERROR_THRESHOLD = 3
DEGRADED_WINDOW_MINUTES = 5

RECORD_TIMEOUT_S = "3"        # initial silence before Twilio gives up on <Record>
RECORD_MAX_LENGTH_S = "30"

POLL_INTERVAL_S = 2
MAX_POLL_ATTEMPTS = 10        # ~20s of total hold before giving up

# Mirrors static/js/app.js's MAX_REPROMPTS=2 — same tolerance for silence,
# reusing the same pre-recorded static/audio/reprompt.wav.
MAX_REPROMPTS = 2

HOLD_MESSAGE = "少々お待ちください。"
TELEPHONY_TIMEOUT_MESSAGE = (
    "申し訳ございません、システムの応答に時間がかかっております。"
    "恐れ入りますが、後ほどおかけ直しください。失礼いたします。"
)

# call_id -> {"ready": bool, "audio_url": str|None, "say_text": str|None, "ended": bool}
# In-memory result box for the in-flight background turn, same
# per-process/dies-with-the-process tradeoff as pipeline._STATE.
_PENDING: dict[str, dict] = {}

# call_id -> consecutive turns with no caller speech at all.
_NO_INPUT_STREAK: dict[str, int] = {}


def _base_url() -> str:
    return os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")


def _degraded() -> bool:
    return analytics.recent_error_count(DEGRADED_WINDOW_MINUTES) >= DEGRADED_ERROR_THRESHOLD


def _signing_url(path: str, query: str) -> str:
    """The URL Twilio actually signed. Built from PUBLIC_BASE_URL + path
    rather than trusting request.url wholesale — behind a reverse proxy
    terminating TLS, request.url can report http:// while Twilio signed the
    https:// URL it actually called, which would make every real request
    fail validation."""
    url = f"{_base_url()}{path}"
    return f"{url}?{query}" if query else url


def _validate_twilio_request(request: Request, form: dict) -> bool:
    """Reject anything not genuinely signed by Twilio."""
    token = os.environ.get("TWILIO_AUTH_TOKEN")
    if not token:
        return False
    signature = request.headers.get("X-Twilio-Signature", "")
    url = _signing_url(request.url.path, request.url.query)
    return RequestValidator(token).validate(url, form, signature)


# --- pure TwiML builders (unit-testable without touching Twilio/network) --

def _closed_twiml() -> str:
    vr = VoiceResponse()
    vr.play(f"{_base_url()}/audio/closed.wav")
    vr.hangup()
    return str(vr)


def _incoming_twiml(call_id: str, greeting_urls: list[str]) -> str:
    vr = VoiceResponse()
    for url in greeting_urls:
        vr.play(url)
    vr.record(
        action=f"{_base_url()}/voice/turn?call_id={call_id}",
        method="POST", timeout=RECORD_TIMEOUT_S, max_length=RECORD_MAX_LENGTH_S,
        trim="trim-silence", play_beep=False,
    )
    return str(vr)


def _hold_twiml(call_id: str) -> str:
    vr = VoiceResponse()
    vr.say(HOLD_MESSAGE, language="ja-JP")
    vr.redirect(f"{_base_url()}/voice/turn/wait?call_id={call_id}&attempt=1", method="POST")
    return str(vr)


def _no_input_twiml(call_id: str, streak: int) -> str:
    vr = VoiceResponse()
    if streak > MAX_REPROMPTS:
        vr.play(f"{_base_url()}/audio/reprompt.wav")
        vr.hangup()
        return str(vr)
    vr.play(f"{_base_url()}/audio/reprompt.wav")
    vr.record(
        action=f"{_base_url()}/voice/turn?call_id={call_id}",
        method="POST", timeout=RECORD_TIMEOUT_S, max_length=RECORD_MAX_LENGTH_S,
        trim="trim-silence", play_beep=False,
    )
    return str(vr)


def _timeout_twiml() -> str:
    vr = VoiceResponse()
    vr.say(TELEPHONY_TIMEOUT_MESSAGE, language="ja-JP")
    vr.hangup()
    return str(vr)


def _poll_twiml(call_id: str, attempt: int) -> str:
    """attempt is carried in the redirect URL, not server-side state — a
    stray duplicate Twilio retry just re-polls instead of corrupting a
    counter."""
    vr = VoiceResponse()
    vr.pause(length=POLL_INTERVAL_S)
    vr.redirect(
        f"{_base_url()}/voice/turn/wait?call_id={call_id}&attempt={attempt + 1}", method="POST",
    )
    return str(vr)


def _ready_result_twiml(call_id: str, result: dict, closing_urls: list[str]) -> str:
    vr = VoiceResponse()
    if result.get("audio_url"):
        vr.play(result["audio_url"])
    elif result.get("say_text"):
        # TTS itself was down (pipeline.py's own last-resort case) — Twilio's
        # own TTS still works even when OrcaRouter is fully out, so the
        # caller still hears something instead of silence.
        vr.say(result["say_text"], language="ja-JP")
    if result.get("ended"):
        for url in closing_urls:
            vr.play(url)
        vr.hangup()
    else:
        vr.record(
            action=f"{_base_url()}/voice/turn?call_id={call_id}",
            method="POST", timeout=RECORD_TIMEOUT_S, max_length=RECORD_MAX_LENGTH_S,
            trim="trim-silence", play_beep=False,
        )
    return str(vr)


# --- background processing -------------------------------------------------

async def _process_and_store(call_id: str, recording_url: str, turn_index: int) -> None:
    try:
        resp = await asyncio.to_thread(
            requests.get, f"{recording_url}.wav",
            auth=(os.environ["TWILIO_ACCOUNT_SID"], os.environ["TWILIO_AUTH_TOKEN"]),
            timeout=15,
        )
        resp.raise_for_status()
        result = await pipeline.process_turn(call_id, resp.content, audio_format="wav")

        audio_url = None
        if result.get("reply_audio_b64"):
            wav_path = VOICE_TMP_DIR / f"{call_id}_{turn_index}.wav"
            wav_path.write_bytes(base64.b64decode(result["reply_audio_b64"]))
            audio_url = f"{_base_url()}/voice_tmp/{wav_path.name}"

        _PENDING[call_id] = {
            "ready": True, "audio_url": audio_url,
            "say_text": None if audio_url else result.get("reply_text"),
            "ended": bool(result.get("ended")),
        }
    except Exception as e:  # noqa: BLE001 — must still resolve _PENDING so /wait doesn't loop forever
        print(f"[telephony] turn processing failed for call {call_id}: {type(e).__name__}: {e}", flush=True)
        _PENDING[call_id] = {
            "ready": True, "audio_url": None,
            "say_text": pipeline.PIPELINE_ERROR_MESSAGE, "ended": False,
        }


def _finish_call(call_id: str) -> None:
    _PENDING.pop(call_id, None)
    _NO_INPUT_STREAK.pop(call_id, None)
    try:
        briefing.generate(call_id)
    except Exception as e:  # noqa: BLE001 — never break the TwiML response mid-call
        print(f"[telephony] briefing failed for call {call_id}: {type(e).__name__}: {e}", flush=True)


# --- routes -----------------------------------------------------------------

@router.post("/voice/incoming")
async def voice_incoming(request: Request):
    form = dict(await request.form())
    if not _validate_twilio_request(request, form):
        return Response(status_code=403)

    if not settings.is_open_now() or _degraded():
        return Response(content=_closed_twiml(), media_type="application/xml")

    call_id = form.get("CallSid")
    ledger.start_call(channel="phone", call_id=call_id)
    pipeline.init_state(call_id)
    greeting_urls = [f"{_base_url()}/announcements/{p['id']}.wav"
                      for p in announcements.list_playable("pre_listen")]
    return Response(content=_incoming_twiml(call_id, greeting_urls), media_type="application/xml")


@router.post("/voice/turn")
async def voice_turn(request: Request):
    form = dict(await request.form())
    if not _validate_twilio_request(request, form):
        return Response(status_code=403)

    call_id = request.query_params.get("call_id") or form.get("CallSid")
    recording_url = form.get("RecordingUrl")

    if not recording_url:
        streak = _NO_INPUT_STREAK.get(call_id, 0) + 1
        _NO_INPUT_STREAK[call_id] = streak
        if streak > MAX_REPROMPTS:
            _finish_call(call_id)
        return Response(content=_no_input_twiml(call_id, streak), media_type="application/xml")

    _NO_INPUT_STREAK[call_id] = 0
    state = pipeline.get_state(call_id)
    turn_index = state["turn_index"]
    _PENDING[call_id] = {"ready": False, "audio_url": None, "say_text": None, "ended": False}
    asyncio.create_task(_process_and_store(call_id, recording_url, turn_index))
    return Response(content=_hold_twiml(call_id), media_type="application/xml")


@router.post("/voice/turn/wait")
async def voice_turn_wait(request: Request):
    form = dict(await request.form())
    if not _validate_twilio_request(request, form):
        return Response(status_code=403)

    call_id = request.query_params.get("call_id", "")
    attempt = int(request.query_params.get("attempt", "1"))

    result = _PENDING.get(call_id)
    if not result or not result.get("ready"):
        if attempt >= MAX_POLL_ATTEMPTS:
            _finish_call(call_id)
            return Response(content=_timeout_twiml(), media_type="application/xml")
        return Response(content=_poll_twiml(call_id, attempt), media_type="application/xml")

    _PENDING.pop(call_id, None)
    closing_urls = []
    if result.get("ended"):
        closing_urls = [f"{_base_url()}/announcements/{p['id']}.wav"
                          for p in announcements.list_playable("closing")]
    twiml = _ready_result_twiml(call_id, result, closing_urls)
    if result.get("ended"):
        _finish_call(call_id)
    return Response(content=twiml, media_type="application/xml")
