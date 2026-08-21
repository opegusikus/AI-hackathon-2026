"""
FastAPI app + routes. Thin HTTP layer over the pipeline and ledger.

Startup: apply the DB schema and sync live pricing from OrcaRouter.
Endpoints:
  POST /api/call              -> {call_id}
  POST /api/turn              -> multipart (call_id, audio) -> turn JSON
  POST /api/call/{id}/end     -> handoff briefing (stub until T-06)
  GET  /api/stats             -> analytics slide data
  GET  /api/health            -> {status}
Static demo page served from static/ at the root.
"""

import asyncio
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, Depends, FastAPI, File, Form, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from app import analytics, announcements, auth, briefing, faq, ledger, pipeline, settings, simulate, telephony, warmup
from app.llm import get_client

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "tsunagi.db"
STATIC_DIR = ROOT / "static"

_AUDIO_EXT_TO_FORMAT = {
    ".wav": "wav", ".mp3": "mp3", ".webm": "webm", ".ogg": "ogg", ".m4a": "m4a",
}


def _log(msg: str) -> None:
    print(f"[startup] {msg}", flush=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    ledger.init_db(DB_PATH)
    client = get_client()
    try:
        n = ledger.sync_pricing(client)
        _log(f"synced {n} pricing rows from OrcaRouter")
    except Exception as e:  # noqa: BLE001 — pricing sync must not block boot
        _log(f"WARNING: pricing sync failed: {e}")
    try:
        m = faq.init(client)
        _log(f"FAQ ready: {m} entries embedded/loaded")
    except Exception as e:  # noqa: BLE001 — FAQ must not block boot
        _log(f"WARNING: FAQ init failed: {e}")
    # Warm every stage-model so the FIRST live turn isn't cold (~15s ASR). This
    # moves cold-start latency to boot. Disable with WARMUP=0.
    if os.environ.get("WARMUP", "1") != "0":
        try:
            t0 = time.perf_counter()
            lines = warmup.warm(client)
            _log(f"model warmup in {int((time.perf_counter()-t0)*1000)}ms: " + " | ".join(lines))
        except Exception as e:  # noqa: BLE001 — warmup must not block boot
            _log(f"WARNING: warmup failed: {e}")
    _log("ready")
    yield


app = FastAPI(title="Tsunagi", lifespan=lifespan)

# CORS: localhost only (any port), for the local demo page + curl.
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"http://(localhost|127\.0\.0\.1)(:\d+)?",
    allow_methods=["*"],
    allow_headers=["*"],
)

# Twilio Voice webhooks (/voice/incoming, /voice/turn, /voice/turn/wait) —
# server-to-server, not browser traffic, so the CORS restriction above
# doesn't apply to them.
app.include_router(telephony.router)


def _derive_format(filename: str | None, content_type: str | None) -> str:
    if filename:
        ext = Path(filename).suffix.lower()
        if ext in _AUDIO_EXT_TO_FORMAT:
            return _AUDIO_EXT_TO_FORMAT[ext]
    if content_type:
        if "webm" in content_type:
            return "webm"
        if "wav" in content_type:
            return "wav"
        if "mpeg" in content_type or "mp3" in content_type:
            return "mp3"
        if "ogg" in content_type:
            return "ogg"
    return "wav"  # curl-with-a-WAV is the T-03 done-when default


# 3+ failed llm_calls rows in the last 5 minutes -> treat OrcaRouter as
# degraded. One isolated failure (primary attempt failing while the fallback
# still succeeds) shouldn't trip this; a real outage produces a burst.
DEGRADED_ERROR_THRESHOLD = 3
DEGRADED_WINDOW_MINUTES = 5


@app.get("/api/health")
async def health():
    n = analytics.recent_error_count(DEGRADED_WINDOW_MINUTES)
    status = "degraded" if n >= DEGRADED_ERROR_THRESHOLD else "ok"
    return {"status": status, "recent_errors": n}


# Silence noisy 404s from automatic browser probes (favicon is also set inline
# in index.html; Chrome DevTools probes this well-known path).
@app.get("/.well-known/appspecific/com.chrome.devtools.json")
async def _devtools_probe():
    return Response(status_code=204)


@app.post("/api/call")
async def create_call():
    # Don't let a customer walk into a conversation the system can't
    # actually carry — check health before minting the call, not after the
    # first turn fails.
    n = analytics.recent_error_count(DEGRADED_WINDOW_MINUTES)
    if n >= DEGRADED_ERROR_THRESHOLD:
        return Response(
            status_code=503,
            content="system degraded — recent LLM failures exceeded threshold",
        )
    call_id = ledger.start_call(channel="browser")
    pipeline.init_state(call_id)
    return {"call_id": call_id}


@app.post("/api/turn")
async def api_turn(call_id: str = Form(...), audio: UploadFile = File(...)):
    audio_bytes = await audio.read()
    fmt = _derive_format(audio.filename, audio.content_type)
    return await pipeline.process_turn(call_id, audio_bytes, audio_format=fmt)


@app.post("/api/call/{call_id}/end")
async def end_call(call_id: str):
    return briefing.generate(call_id)


@app.get("/api/simulate/scenarios", dependencies=[Depends(auth.require_auth)])
async def list_scenarios():
    """Available AI-vs-AI test scenarios, for the simulator page's dropdown."""
    return {
        "scenarios": [
            {"key": k, "title": v["title"]} for k, v in simulate.SCENARIOS.items()
        ]
    }


@app.post("/api/simulate/{scenario_key}", dependencies=[Depends(auth.require_auth)])
async def run_simulation(scenario_key: str):
    """Start one AI-customer-vs-AI-agent scenario as a background job and
    return immediately — a full run can legitimately take minutes (several
    turns x TTS+ASR+LLM each), so the caller polls /api/simulate/jobs/{id}
    for progress instead of blocking on one request. Dev/test tool, not the
    live call path."""
    try:
        job_id = simulate.start_job(scenario_key)
    except ValueError as e:
        return Response(status_code=404, content=str(e))
    return {"job_id": job_id}


@app.get("/api/simulate/jobs/{job_id}", dependencies=[Depends(auth.require_auth)])
async def get_simulation_job(job_id: str):
    job = simulate.get_job(job_id)
    if job is None:
        return Response(status_code=404, content="unknown job_id")
    return job


@app.post("/api/simulate/jobs/{job_id}/cancel", dependencies=[Depends(auth.require_auth)])
async def cancel_simulation_job(job_id: str):
    if not simulate.cancel_job(job_id):
        return Response(status_code=404, content="unknown or already-finished job_id")
    return {"job_id": job_id, "status": "cancelling"}


_LOGIN_ERRORS = {"1": "ユーザー名またはパスワードが正しくありません。"}
_REGISTER_ERRORS = {
    "invalid": "ユーザー名とパスワード（4文字以上）を入力してください。",
    "mismatch": "パスワードが一致しません。",
    "taken": "そのユーザー名は既に使われています。",
}


def _render_auth_page(filename: str, error: str | None, messages: dict, next_path: str = "/operator") -> HTMLResponse:
    """login.html/register.html are plain static files with two textual
    placeholders — no template engine needed for something this small."""
    html = (STATIC_DIR / "pages" / filename).read_text(encoding="utf-8")
    error_html = f'<div class="auth-error">{messages[error]}</div>' if error in messages else ""
    html = html.replace("{{ERROR_HTML}}", error_html).replace("{{NEXT}}", next_path)
    return HTMLResponse(html)


@app.get("/login")
async def login_page(next: str = "/operator", error: str | None = None):
    return _render_auth_page("login.html", error, _LOGIN_ERRORS, next)


@app.post("/login")
async def login_submit(username: str = Form(...), password: str = Form(...), next: str = Form("/operator")):
    if not auth.verify_credentials(username, password):
        return RedirectResponse(f"/login?error=1&next={next}", status_code=303)
    token = auth.create_session(username)
    resp = RedirectResponse(next or "/operator", status_code=303)
    auth.set_session_cookie(resp, token)
    return resp


@app.get("/register")
async def register_page(error: str | None = None):
    return _render_auth_page("register.html", error, _REGISTER_ERRORS)


@app.post("/register")
async def register_submit(username: str = Form(...), password: str = Form(...), password2: str = Form(...)):
    if password != password2:
        return RedirectResponse("/register?error=mismatch", status_code=303)
    account, error = auth.create_account(username, password)
    if account is None:
        return RedirectResponse(f"/register?error={error}", status_code=303)
    token = auth.create_session(account["username"])
    resp = RedirectResponse("/operator", status_code=303)
    auth.set_session_cookie(resp, token)
    return resp


@app.post("/logout")
async def logout(request: Request):
    auth.destroy_session(request.cookies.get(auth.COOKIE_NAME))
    resp = RedirectResponse("/login", status_code=303)
    auth.clear_session_cookie(resp)
    return resp


@app.get("/operator")
async def operator_page(request: Request):
    """Serve the operator board at the clean /operator path (not
    /operator.html). Redirects to /login rather than the 401 the API routes
    use — this is the page a person actually navigates to first."""
    # auth.AUTH_ENABLED is temporarily False (hackathon demo) — see app/auth.py.
    if auth.AUTH_ENABLED and not auth.get_session_user(request.cookies.get(auth.COOKIE_NAME)):
        return RedirectResponse("/login?next=/operator")
    return FileResponse(STATIC_DIR / "pages" / "operator.html")


@app.get("/settings")
async def settings_page(request: Request):
    # auth.AUTH_ENABLED is temporarily False (hackathon demo) — see app/auth.py.
    if auth.AUTH_ENABLED and not auth.get_session_user(request.cookies.get(auth.COOKIE_NAME)):
        return RedirectResponse("/login?next=/settings")
    return FileResponse(STATIC_DIR / "pages" / "settings.html")


@app.get("/")
async def index_page():
    return FileResponse(STATIC_DIR / "pages" / "index.html")


@app.get("/api/settings", dependencies=[Depends(auth.require_auth)])
async def get_settings():
    return {
        "settings": settings.get_all(),
        "business_hours": settings.get_business_hours(),
        "holidays": settings.list_holidays(),
        "contacts": settings.list_contacts(),
        "valid_voices": list(settings.VALID_VOICES),
    }


@app.put("/api/settings", dependencies=[Depends(auth.require_auth)])
async def update_settings(body: dict = Body(...)):
    settings.set_many(body)
    return {"settings": settings.get_all()}


@app.put("/api/settings/hours", dependencies=[Depends(auth.require_auth)])
async def update_business_hours(body: dict = Body(...)):
    settings.set_business_hours(body.get("hours") or [])
    return {"business_hours": settings.get_business_hours()}


@app.get("/api/settings/contacts", dependencies=[Depends(auth.require_auth)])
async def list_contacts(type: str | None = None):
    return {"contacts": settings.list_contacts(type)}


@app.post("/api/settings/contacts", dependencies=[Depends(auth.require_auth)])
async def create_contact(body: dict = Body(...)):
    contact = settings.add_contact(body.get("type", ""), body.get("label", ""), body.get("value", ""))
    if contact is None:
        return Response(status_code=400, content="type must be 'phone' or 'address', label/value required")
    return contact


@app.put("/api/settings/contacts/{contact_id}", dependencies=[Depends(auth.require_auth)])
async def update_contact(contact_id: str, body: dict = Body(...)):
    if not settings.update_contact(contact_id, body.get("label", ""), body.get("value", "")):
        return Response(status_code=404, content="unknown contact")
    return {"id": contact_id}


@app.delete("/api/settings/contacts/{contact_id}", dependencies=[Depends(auth.require_auth)])
async def delete_contact(contact_id: str):
    if not settings.delete_contact(contact_id):
        return Response(status_code=404, content="unknown contact")
    return {"id": contact_id}


@app.get("/api/settings/holidays", dependencies=[Depends(auth.require_auth)])
async def list_holidays():
    return {"holidays": settings.list_holidays()}


@app.post("/api/settings/holidays", dependencies=[Depends(auth.require_auth)])
async def create_holiday(body: dict = Body(...)):
    date = body.get("date", "")
    if not date:
        return Response(status_code=400, content="date is required")
    settings.add_holiday(date, body.get("label", ""), body.get("is_closed", True))
    return {"date": date}


@app.delete("/api/settings/holidays/{date}", dependencies=[Depends(auth.require_auth)])
async def delete_holiday(date: str):
    if not settings.delete_holiday(date):
        return Response(status_code=404, content="unknown holiday date")
    return {"date": date}


@app.get("/api/settings/faq", dependencies=[Depends(auth.require_auth)])
async def list_faq():
    return {"entries": faq.list_entries()}


@app.post("/api/settings/faq", dependencies=[Depends(auth.require_auth)])
async def create_faq(body: dict = Body(...)):
    return faq.add_entry(body.get("q", ""), body.get("a", ""), body.get("tags") or [])


@app.put("/api/settings/faq/{entry_id}", dependencies=[Depends(auth.require_auth)])
async def update_faq(entry_id: str, body: dict = Body(...)):
    if not faq.update_entry(entry_id, body.get("q", ""), body.get("a", ""), body.get("tags") or []):
        return Response(status_code=404, content="unknown faq entry")
    return {"id": entry_id}


@app.delete("/api/settings/faq/{entry_id}", dependencies=[Depends(auth.require_auth)])
async def delete_faq(entry_id: str):
    if not faq.delete_entry(entry_id):
        return Response(status_code=404, content="unknown faq entry")
    return {"id": entry_id}


@app.post("/api/settings/audio/regenerate", dependencies=[Depends(auth.require_auth)])
async def regenerate_audio():
    ok = await asyncio.to_thread(pipeline.regenerate_closed_audio)
    if not ok:
        return Response(status_code=502, content="TTS generation failed — closed.wav left unchanged")
    return {"status": "ok"}


# --- pre-listen / closing announcement phrases ------------------------------

@app.get("/api/announcements/{slot}")
async def get_playable_announcements(slot: str):
    """Public (no settings context) — the live call page fetches this at
    call start/end. Only returns phrases with generated, non-stale audio."""
    if slot not in announcements.VALID_SLOTS:
        return Response(status_code=404, content="unknown slot")
    phrases = announcements.list_playable(slot)
    return {"phrases": [{"id": p["id"], "audio_url": f"/announcements/{p['id']}.wav"} for p in phrases]}


@app.get("/api/settings/announcements", dependencies=[Depends(auth.require_auth)])
async def list_announcement_phrases(slot: str | None = None):
    return {"phrases": announcements.list_phrases(slot)}


@app.post("/api/settings/announcements", dependencies=[Depends(auth.require_auth)])
async def create_announcement_phrase(body: dict = Body(...)):
    phrase = announcements.add_phrase(body.get("slot", ""), body.get("text", ""))
    if phrase is None:
        return Response(status_code=400, content="slot must be 'pre_listen' or 'closing', text required")
    return phrase


@app.put("/api/settings/announcements/{phrase_id}", dependencies=[Depends(auth.require_auth)])
async def update_announcement_phrase(phrase_id: str, body: dict = Body(...)):
    if not announcements.update_phrase(phrase_id, body.get("text", "")):
        return Response(status_code=404, content="unknown phrase")
    return {"id": phrase_id}


@app.delete("/api/settings/announcements/{phrase_id}", dependencies=[Depends(auth.require_auth)])
async def delete_announcement_phrase(phrase_id: str):
    if not announcements.delete_phrase(phrase_id):
        return Response(status_code=404, content="unknown phrase")
    return {"id": phrase_id}


@app.put("/api/settings/announcements/{slot}/order", dependencies=[Depends(auth.require_auth)])
async def reorder_announcement_phrases(slot: str, body: dict = Body(...)):
    if slot not in announcements.VALID_SLOTS:
        return Response(status_code=404, content="unknown slot")
    announcements.reorder_phrases(slot, body.get("order") or [])
    return {"slot": slot}


@app.post("/api/settings/announcements/{phrase_id}/generate", dependencies=[Depends(auth.require_auth)])
async def generate_announcement_audio(phrase_id: str):
    ok = await asyncio.to_thread(announcements.generate_phrase_audio, phrase_id)
    if not ok:
        return Response(status_code=502, content="TTS generation failed — audio left unchanged")
    return {"id": phrase_id, "status": "ok"}


@app.get("/api/operator/board", dependencies=[Depends(auth.require_auth)])
async def get_operator_board():
    """Finished calls grouped into new/processing/archived for the operator
    ticket board. No cost fields — see analytics.operator_board()."""
    return analytics.operator_board()


@app.patch("/api/call/{call_id}/status", dependencies=[Depends(auth.require_auth)])
async def set_call_status(call_id: str, body: dict = Body(...)):
    """Move a ticket between operator-board columns (drag and drop)."""
    status = body.get("status")
    if not ledger.set_review_status(call_id, status):
        return Response(status_code=400, content="unknown status or call_id")
    return {"call_id": call_id, "status": status}


@app.get("/api/stats", dependencies=[Depends(auth.require_auth)])
async def get_stats(start: str | None = None, end: str | None = None, mode: str = "current"):
    """start/end are YYYY-MM-DD; both optional, unset = all-time.
    mode: "current" (default) restricts コストの内訳/推論トークン/累計コスト・USD to each
    stage's currently-configured model; "all" removes that restriction.
    Invalid values normalize to "current" inside analytics.stats()."""
    return analytics.stats(start, end, mode)


@app.get("/api/calls", dependencies=[Depends(auth.require_auth)])
async def list_calls(limit: int = 50, include_empty: bool = False):
    """Call history list (operator inbox). Empty calls hidden by default."""
    return {"calls": analytics.call_list(limit, include_empty)}


@app.get("/api/call/{call_id}", dependencies=[Depends(auth.require_auth)])
async def get_call(call_id: str):
    """Full read-only record of one call: conversation, trace, handoff brief."""
    d = analytics.call_detail(call_id)
    if not d:
        return Response(status_code=404)
    return d


# Static demo page last, so it does not shadow /api/*.
if STATIC_DIR.exists():
    app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
