"""
Boot-time model warmup. The first call to each model is cold provider-side
(ASR was ~5-15s cold in testing, ~2s warm), which makes the first live turn on
stage hang awkwardly. Firing one tiny throwaway call per stage-model at startup
moves that cold latency to boot, so the demo's first turn is already warm.

Warmup calls are logged to the ledger under stage="warmup" (call_id NULL) so
they don't skew the real per-stage cost analytics. Cost is negligible.
Disable with WARMUP=0 in .env.
"""

import base64
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app import faq, guard, pipeline
from app.llm import call_llm

_FILLER = Path(__file__).resolve().parents[1] / "static" / "audio" / "filler.wav"


def _jobs(client):
    jobs = [
        ("guard", lambda: call_llm(
            "warmup", guard.GUARD_MODEL, client=client, max_tokens=4,
            reasoning_effort="minimal",
            messages=[{"role": "user", "content": "ok"}])),
        ("reply", lambda: call_llm(
            "warmup", pipeline.REPLY_MODEL, client=client, max_tokens=4,
            messages=[{"role": "user", "content": "ok"}])),
        ("embed", lambda: call_llm(
            "warmup", faq.EMBED_MODEL, endpoint="embeddings", client=client, input="ok")),
        ("tts", lambda: call_llm(
            "warmup", pipeline.TTS_MODEL, endpoint="speech", client=client,
            input="はい", voice=pipeline.TTS_VOICE, response_format="wav")),
    ]
    # Transcribe needs audio input — reuse the committed filler clip so a clean
    # clone works. (The intent model is flash-lite = the reply model, warmed above.)
    if _FILLER.exists():
        b64 = base64.b64encode(_FILLER.read_bytes()).decode("ascii")
        jobs.insert(0, ("transcribe", lambda: call_llm(
            "warmup", pipeline.TRANSCRIBE_MODEL, client=client, max_tokens=4,
            messages=[{"role": "user", "content": [
                {"type": "text", "text": "ok"},
                {"type": "input_audio", "input_audio": {"data": b64, "format": "wav"}},
            ]}])))
    return jobs


def warm(client=None) -> list[str]:
    """Fire all warmup calls in parallel. Returns per-model timing strings."""
    def run(job):
        label, fn = job
        t0 = time.perf_counter()
        try:
            fn()
            status = "ok"
        except Exception as e:  # noqa: BLE001 — warmup must never block boot
            status = f"err:{type(e).__name__}"
        return f"{label} {int((time.perf_counter() - t0) * 1000)}ms {status}"

    jobs = _jobs(client)
    with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
        return list(ex.map(run, jobs))
