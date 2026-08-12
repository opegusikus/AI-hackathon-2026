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

import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, FastAPI, File, Form, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from app import analytics, briefing, faq, ledger, pipeline, simulate, warmup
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


@app.get("/api/simulate/scenarios")
async def list_scenarios():
    """Available AI-vs-AI test scenarios, for the simulator page's dropdown."""
    return {
        "scenarios": [
            {"key": k, "title": v["title"]} for k, v in simulate.SCENARIOS.items()
        ]
    }


@app.post("/api/simulate/{scenario_key}")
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


@app.get("/api/simulate/jobs/{job_id}")
async def get_simulation_job(job_id: str):
    job = simulate.get_job(job_id)
    if job is None:
        return Response(status_code=404, content="unknown job_id")
    return job


@app.post("/api/simulate/jobs/{job_id}/cancel")
async def cancel_simulation_job(job_id: str):
    if not simulate.cancel_job(job_id):
        return Response(status_code=404, content="unknown or already-finished job_id")
    return {"job_id": job_id, "status": "cancelling"}


@app.get("/operator")
async def operator_page():
    """Serve the operator board at the clean /operator path (not /operator.html)."""
    return FileResponse(STATIC_DIR / "operator.html")


@app.get("/api/operator/board")
async def get_operator_board():
    """Finished calls grouped into new/processing/archived for the operator
    ticket board. No cost fields — see analytics.operator_board()."""
    return analytics.operator_board()


@app.patch("/api/call/{call_id}/status")
async def set_call_status(call_id: str, body: dict = Body(...)):
    """Move a ticket between operator-board columns (drag and drop)."""
    status = body.get("status")
    if not ledger.set_review_status(call_id, status):
        return Response(status_code=400, content="unknown status or call_id")
    return {"call_id": call_id, "status": status}


@app.get("/api/stats")
async def get_stats():
    return analytics.stats()


@app.get("/api/calls")
async def list_calls(limit: int = 50, include_empty: bool = False):
    """Call history list (operator inbox). Empty calls hidden by default."""
    return {"calls": analytics.call_list(limit, include_empty)}


@app.get("/api/call/{call_id}")
async def get_call(call_id: str):
    """Full read-only record of one call: conversation, trace, handoff brief."""
    d = analytics.call_detail(call_id)
    if not d:
        return Response(status_code=404)
    return d


# Static demo page last, so it does not shadow /api/*.
if STATIC_DIR.exists():
    app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
