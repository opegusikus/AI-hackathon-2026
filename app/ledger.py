"""
SQLite cost ledger — the scoring deliverable for criterion #6.

Every LLM call in the system writes exactly one row into `llm_calls` via the
`call_llm` wrapper (see llm.py). This module owns all DB access: schema init,
live pricing sync from OrcaRouter, and the call/turn/llm_call writers.

Prices are never hardcoded — they are synced from GET /v1/models into the
`pricing` table and looked up from there.
"""

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

import requests

# JPY conversion lives in exactly one place; USD is the stored/computed unit.
JPY_RATE = 155

_SCHEMA_PATH = Path(__file__).resolve().parents[1] / "db" / "schema.sql"
_DB_PATH: str | None = None


def init_db(path) -> None:
    """Apply the schema. Idempotent — safe to call on every startup."""
    global _DB_PATH
    _DB_PATH = str(path)
    schema = _SCHEMA_PATH.read_text(encoding="utf-8")
    with _connect() as con:
        con.executescript(schema)
        # CREATE TABLE IF NOT EXISTS above doesn't add columns to a DB that
        # already existed pre-review_status. ALTER is a no-op once applied.
        cols = {r["name"] for r in con.execute("PRAGMA table_info(calls)")}
        if "review_status" not in cols:
            con.execute("ALTER TABLE calls ADD COLUMN review_status TEXT NOT NULL DEFAULT 'new'")
        if "category" not in cols:
            con.execute("ALTER TABLE calls ADD COLUMN category TEXT")
        llm_cols = {r["name"] for r in con.execute("PRAGMA table_info(llm_calls)")}
        if "rescued" not in llm_cols:
            con.execute("ALTER TABLE llm_calls ADD COLUMN rescued INTEGER NOT NULL DEFAULT 0")
        brief_cols = {r["name"] for r in con.execute("PRAGMA table_info(briefings)")}
        if "notes" not in brief_cols:
            con.execute("ALTER TABLE briefings ADD COLUMN notes TEXT")
        if "flagged" not in brief_cols:
            con.execute("ALTER TABLE briefings ADD COLUMN flagged INTEGER NOT NULL DEFAULT 0")
        if "ai_failed" not in brief_cols:
            con.execute("ALTER TABLE briefings ADD COLUMN ai_failed INTEGER NOT NULL DEFAULT 0")


def _connect() -> sqlite3.Connection:
    if _DB_PATH is None:
        raise RuntimeError("init_db(path) must be called before using the ledger.")
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_float(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# --- pricing --------------------------------------------------------------

def sync_pricing(client) -> int:
    """GET /v1/models and upsert every entry that carries a `pricing` object.

    Takes an OpenAI client (for base_url + api_key); fetches raw JSON via
    requests because the custom `pricing` fields are not exposed by the typed
    SDK model objects. Returns the number of rows upserted.
    """
    base_url = str(client.base_url).rstrip("/")
    api_key = client.api_key
    resp = requests.get(
        f"{base_url}/models",
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=30,
    )
    resp.raise_for_status()
    payload = resp.json()
    entries = payload.get("data", payload) if isinstance(payload, dict) else payload

    fetched_at = _utcnow()
    n = 0
    with _connect() as con:
        for m in entries:
            pricing = m.get("pricing")
            if not pricing:
                continue
            model_id = m.get("id") or m.get("model")
            if not model_id:
                continue
            # OrcaRouter returns per-million prices as strings, e.g. "0.100000".
            prompt_pm = _to_float(pricing.get("prompt_per_million"))
            completion_pm = _to_float(pricing.get("completion_per_million"))
            # supported_endpoint_types is the most useful capability signal here.
            modalities = m.get("supported_endpoint_types") or m.get("modalities")
            con.execute(
                """
                INSERT INTO pricing (model, prompt_per_million, completion_per_million,
                                     context_length, modalities, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(model) DO UPDATE SET
                    prompt_per_million     = excluded.prompt_per_million,
                    completion_per_million = excluded.completion_per_million,
                    context_length         = excluded.context_length,
                    modalities             = excluded.modalities,
                    fetched_at             = excluded.fetched_at
                """,
                (
                    model_id, prompt_pm, completion_pm,
                    m.get("context_length"),
                    json.dumps(modalities, ensure_ascii=False) if modalities is not None else None,
                    fetched_at,
                ),
            )
            n += 1
    return n


def pricing_lookup(model: str):
    """Return the pricing row for `model`, or None. Falls back to a provider-
    prefix-insensitive match, since served model names often drop the prefix
    ('gemini-2.5-flash-lite' vs 'google/gemini-2.5-flash-lite', or auto-routed
    'qwen3.7-plus' vs 'qwen/qwen3.7-plus')."""
    if not model:
        return None
    with _connect() as con:
        row = con.execute("SELECT * FROM pricing WHERE model = ?", (model,)).fetchone()
        if row is None:
            row = con.execute(
                "SELECT * FROM pricing WHERE model LIKE ? LIMIT 1", (f"%/{model}",)
            ).fetchone()
        return row


# --- calls / turns --------------------------------------------------------

def start_call(channel: str = "browser", call_id: str | None = None) -> str:
    call_id = call_id or str(uuid.uuid4())
    with _connect() as con:
        con.execute(
            "INSERT INTO calls (id, started_at, channel) VALUES (?, ?, ?)",
            (call_id, _utcnow(), channel),
        )
    return call_id


def end_call(call_id: str, outcome: str | None = None, category: str | None = None) -> None:
    ended_at = _utcnow()
    with _connect() as con:
        row = con.execute(
            "SELECT started_at FROM calls WHERE id = ?", (call_id,)
        ).fetchone()
        duration_ms = None
        if row and row["started_at"]:
            try:
                started = datetime.fromisoformat(row["started_at"])
                duration_ms = int(
                    (datetime.fromisoformat(ended_at) - started).total_seconds() * 1000
                )
            except ValueError:
                duration_ms = None
        con.execute(
            """
            UPDATE calls
               SET ended_at    = ?,
                   outcome     = COALESCE(?, outcome),
                   category    = COALESCE(?, category),
                   duration_ms = ?
             WHERE id = ?
            """,
            (ended_at, outcome, category, duration_ms, call_id),
        )
    recompute_call_totals(call_id)


_REVIEW_STATUSES = {"new", "processing", "archived"}


def set_review_status(call_id: str, status: str) -> bool:
    """Move a ticket between the operator board's columns. Returns False for
    an unknown status or call_id (caller decides how to surface that)."""
    if status not in _REVIEW_STATUSES:
        return False
    with _connect() as con:
        cur = con.execute(
            "UPDATE calls SET review_status = ? WHERE id = ?", (status, call_id)
        )
        return cur.rowcount > 0


def log_turn(call_id: str, turn_index: int, *, caller_text: str | None = None,
             agent_text: str | None = None, intent: str | None = None,
             confidence: float | None = None, escalated: bool = False) -> None:
    with _connect() as con:
        con.execute(
            """
            INSERT INTO turns (call_id, turn_index, caller_text, agent_text,
                               intent, confidence, escalated, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (call_id, turn_index, caller_text, agent_text, intent, confidence,
             int(bool(escalated)), _utcnow()),
        )
        con.execute(
            "UPDATE calls SET turn_count = turn_count + 1 WHERE id = ?", (call_id,)
        )


# --- llm_calls (the scoring table) ---------------------------------------

_LLM_COLUMNS = (
    "call_id", "turn_index", "stage", "requested_model", "served_model",
    "prompt_tokens", "completion_tokens", "reasoning_tokens", "cached_tokens",
    "cost_usd", "latency_ms", "status", "attempt", "error", "created_at",
)


def log_llm_call(**fields) -> int:
    """Insert one row into llm_calls. Called for every attempt, success or
    failure. Returns the new row id."""
    fields.setdefault("created_at", _utcnow())
    fields.setdefault("attempt", 1)
    values = [fields.get(col) for col in _LLM_COLUMNS]
    placeholders = ", ".join("?" * len(_LLM_COLUMNS))
    with _connect() as con:
        cur = con.execute(
            f"INSERT INTO llm_calls ({', '.join(_LLM_COLUMNS)}) VALUES ({placeholders})",
            values,
        )
        return cur.lastrowid


def mark_rescued(row_id: int) -> None:
    """Flag a failed llm_calls row whose fallback attempt then succeeded. The
    row (and its error text) stays for cost/audit honesty; the flag only keeps
    it out of the health gate (analytics.recent_error_count), since the turn
    it belonged to did not actually fail."""
    with _connect() as con:
        con.execute("UPDATE llm_calls SET rescued = 1 WHERE id = ?", (row_id,))


def get_turns(call_id: str) -> list:
    """Return this call's turns in order (for the handoff briefing)."""
    with _connect() as con:
        return con.execute(
            "SELECT turn_index, caller_text, agent_text, intent, escalated "
            "FROM turns WHERE call_id = ? ORDER BY turn_index, id",
            (call_id,),
        ).fetchall()


def save_briefing(call_id: str, *, summary=None, caller_name=None,
                  callback_phone=None, urgency=None, notes=None, flagged=False,
                  ai_failed=False) -> None:
    """Upsert the operator handoff brief. key_facts is not persisted (no column
    in the authoritative schema) — it is returned live to the demo card only."""
    with _connect() as con:
        con.execute(
            """
            INSERT INTO briefings (call_id, summary, caller_name, callback_phone,
                                   urgency, notes, flagged, ai_failed, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(call_id) DO UPDATE SET
                summary=excluded.summary, caller_name=excluded.caller_name,
                callback_phone=excluded.callback_phone, urgency=excluded.urgency,
                notes=excluded.notes, flagged=excluded.flagged, ai_failed=excluded.ai_failed,
                created_at=excluded.created_at
            """,
            (call_id, summary, caller_name, callback_phone, urgency,
             notes, int(bool(flagged)), int(bool(ai_failed)), _utcnow()),
        )


def call_cost_usd(call_id: str) -> float:
    """Live sum of this call's llm_calls cost (for per-call budget checks)."""
    with _connect() as con:
        row = con.execute(
            "SELECT COALESCE(SUM(cost_usd), 0.0) AS t FROM llm_calls WHERE call_id = ?",
            (call_id,),
        ).fetchone()
    return row["t"] or 0.0


def day_cost_usd() -> float:
    """Total cost across all calls for today (UTC) — for the per-day budget cap."""
    today = datetime.now(timezone.utc).date().isoformat()
    with _connect() as con:
        row = con.execute(
            "SELECT COALESCE(SUM(cost_usd), 0.0) AS t FROM llm_calls "
            "WHERE substr(created_at, 1, 10) = ?",
            (today,),
        ).fetchone()
    return row["t"] or 0.0


def recompute_call_totals(call_id: str) -> float:
    """Sum this call's llm_calls into calls.total_cost_usd. Returns the total."""
    with _connect() as con:
        row = con.execute(
            "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM llm_calls WHERE call_id = ?",
            (call_id,),
        ).fetchone()
        total = row["total"] or 0.0
        con.execute(
            "UPDATE calls SET total_cost_usd = ? WHERE id = ?", (total, call_id)
        )
    return total
