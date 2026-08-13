"""
Fixed, pre-recorded phrases played automatically at the edges of a call —
before the AI starts listening ("pre_listen" slot) and at call end/handoff
("closing" slot). The ongoing conversation in between stays fully dynamic
(LLM-driven, unchanged) — this is not a scripting system for the
conversation itself, just for mandatory/branding announcements a company
wants said verbatim ("this call may be recorded", etc).

Every call plays the full queue for a slot, in sort_order, every time — no
per-phrase conditions in this pass (see docs/plan discussion: that was the
explicit scope agreed before building this).

Audio generation reuses the same TTS model/voice as the rest of the app
(app.pipeline.TTS_MODEL / settings.tts_voice) and is an explicit action only
— never automatic — same as pipeline.regenerate_closed_audio(). Editing a
phrase's text clears its audio_generated_at stamp (marks it stale) so the
settings UI can flag "regenerate needed" instead of silently playing
outdated audio.
"""

import uuid
from pathlib import Path

from app import ledger
from app.llm import call_llm

ROOT = Path(__file__).resolve().parents[1]
AUDIO_DIR = ROOT / "static" / "announcements"

VALID_SLOTS = ("pre_listen", "closing")


def list_phrases(slot: str | None = None) -> list[dict]:
    with ledger._connect() as con:
        if slot:
            rows = con.execute(
                "SELECT * FROM announcement_phrases WHERE slot = ? ORDER BY sort_order, rowid", (slot,)
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT * FROM announcement_phrases ORDER BY slot, sort_order, rowid"
            ).fetchall()
    return [dict(r) for r in rows]


def list_playable(slot: str) -> list[dict]:
    """Only phrases with generated (non-stale) audio, in order — what the
    live call page actually fetches and plays. A phrase with no audio yet
    is silently skipped rather than blocking the call on missing audio."""
    return [p for p in list_phrases(slot) if p.get("audio_generated_at") and _audio_path(p["id"]).exists()]


def _audio_path(phrase_id: str) -> Path:
    return AUDIO_DIR / f"{phrase_id}.wav"


def add_phrase(slot: str, text: str) -> dict | None:
    if slot not in VALID_SLOTS or not text.strip():
        return None
    phrase_id = str(uuid.uuid4())
    with ledger._connect() as con:
        n = con.execute(
            "SELECT COUNT(*) AS n FROM announcement_phrases WHERE slot = ?", (slot,)
        ).fetchone()["n"]
        con.execute(
            "INSERT INTO announcement_phrases (id, slot, text, sort_order, audio_generated_at) "
            "VALUES (?, ?, ?, ?, NULL)",
            (phrase_id, slot, text.strip(), n),
        )
    return {"id": phrase_id, "slot": slot, "text": text.strip(), "sort_order": n, "audio_generated_at": None}


def update_phrase(phrase_id: str, text: str) -> bool:
    """Changing the text invalidates any existing audio — it no longer
    matches what would be spoken, so it's marked stale (not deleted; the old
    file stays on disk until regenerated/overwritten, harmless either way)."""
    with ledger._connect() as con:
        cur = con.execute(
            "UPDATE announcement_phrases SET text = ?, audio_generated_at = NULL WHERE id = ?",
            (text.strip(), phrase_id),
        )
        return cur.rowcount > 0


def delete_phrase(phrase_id: str) -> bool:
    with ledger._connect() as con:
        cur = con.execute("DELETE FROM announcement_phrases WHERE id = ?", (phrase_id,))
        if cur.rowcount == 0:
            return False
    _audio_path(phrase_id).unlink(missing_ok=True)
    return True


def reorder_phrases(slot: str, ordered_ids: list[str]) -> None:
    with ledger._connect() as con:
        for i, phrase_id in enumerate(ordered_ids):
            con.execute(
                "UPDATE announcement_phrases SET sort_order = ? WHERE id = ? AND slot = ?",
                (i, phrase_id, slot),
            )


def generate_phrase_audio(phrase_id: str, client=None) -> bool:
    """Explicit action only, never automatic — a failure here must not
    silently leave stale/missing audio in place without the admin knowing."""
    from app import pipeline, settings  # deferred: pipeline imports settings, avoid any import-order surprise

    with ledger._connect() as con:
        row = con.execute("SELECT * FROM announcement_phrases WHERE id = ?", (phrase_id,)).fetchone()
    if row is None:
        return False

    voice = settings.get("tts_voice") or pipeline.TTS_VOICE
    try:
        resp, _trace = call_llm(
            "tts", pipeline.TTS_MODEL, endpoint="speech", client=client,
            input=row["text"], voice=voice, response_format="wav",
        )
    except Exception:
        return False

    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    _audio_path(phrase_id).write_bytes(resp.content)
    with ledger._connect() as con:
        con.execute(
            "UPDATE announcement_phrases SET audio_generated_at = ? WHERE id = ?",
            (ledger._utcnow(), phrase_id),
        )
    return True
