"""
Slide-ready queries over the ledger. Exposed at GET /api/stats and rendered on
the demo page. SQL mirrors 02_DATA_MODEL.md.
"""

from app import ledger
from app import briefing, faq, guard, pipeline

# stage -> the model constant currently configured as PRIMARY for that stage.
# Matched against requested_model (exact string, no provider-prefix ambiguity
# — see served_model note in app/llm.py compute_cost()). A stage's fallback
# constant (e.g. REPLY_FALLBACK, TRANSCRIBE_FALLBACK) is deliberately absent:
# a fallback-triggered attempt is not "currently configured", it's a failover.
CURRENT_MODEL_BY_STAGE = {
    "guard": guard.GUARD_MODEL,
    "transcribe": pipeline.TRANSCRIBE_MODEL,
    "intent": pipeline.INTENT_MODEL,
    "retrieve": faq.EMBED_MODEL,
    "reply": pipeline.REPLY_MODEL,
    "tts": pipeline.TTS_MODEL,
    "briefing": briefing.BRIEFING_MODEL,
}


def _current_model_filter() -> tuple[str, list[str]]:
    """Parameterized SQL fragment restricting rows to (stage, requested_model)
    pairs in CURRENT_MODEL_BY_STAGE. No string-interpolated model values."""
    pairs = list(CURRENT_MODEL_BY_STAGE.items())
    placeholders = ", ".join("(?, ?)" for _ in pairs)
    params: list[str] = []
    for stage, model in pairs:
        params.extend([stage, model])
    return f"AND (stage, requested_model) IN ({placeholders})", params


_PER_CALL = """
SELECT id, turn_count, outcome,
       ROUND(total_cost_usd, 6)         AS usd,
       ROUND(total_cost_usd * ?, 2)     AS jpy
FROM calls {where} ORDER BY started_at DESC LIMIT 20
"""

_BY_STAGE = """
SELECT stage, served_model, COUNT(*) AS calls,
       SUM(prompt_tokens) AS in_tok, SUM(completion_tokens) AS out_tok,
       ROUND(SUM(cost_usd), 6) AS usd,
       ROUND(AVG(latency_ms))  AS avg_ms
FROM llm_calls WHERE stage NOT IN ('warmup', 'sim_customer') {and_range} {current_filter}
GROUP BY stage, served_model ORDER BY usd DESC
"""

_REASONING_WASTE = """
SELECT stage, served_model,
       SUM(reasoning_tokens)  AS reasoning,
       SUM(completion_tokens) AS total_out,
       ROUND(100.0 * SUM(reasoning_tokens) / NULLIF(SUM(completion_tokens), 0), 1) AS pct
FROM llm_calls WHERE stage NOT IN ('warmup', 'sim_customer') {and_range} {current_filter}
GROUP BY stage, served_model ORDER BY reasoning DESC
"""

_TOTALS = """
SELECT COUNT(*) AS calls, COALESCE(SUM(total_cost_usd), 0) AS usd
FROM calls {where}
"""

# call_id IS NOT NULL keeps this comparable to _TOTALS (which sums
# calls.total_cost_usd, inherently call-scoped): without it, orphaned
# llm_calls rows from ad-hoc/dev invocations with no call_id inflate the
# "current" KPI total past the "all" total it's meant to be a filtered
# subset of. _BY_STAGE/_REASONING_WASTE keep their pre-existing behavior
# (no call_id filter) since that's unchanged from before this toggle existed.
_CURRENT_TOTALS_USD = """
SELECT COALESCE(ROUND(SUM(cost_usd), 6), 0) AS usd
FROM llm_calls
WHERE stage NOT IN ('warmup', 'sim_customer') AND call_id IS NOT NULL {and_range} {current_filter}
"""


def recent_error_count(minutes: int = 5) -> int:
    """Failed llm_calls rows in the last N minutes, EXCLUDING warmup/
    sim_customer — same exclusion as the cost dashboard queries above, for a
    different reason here: warmup runs on every server restart (a dev doing
    several restarts in a row during iteration generates a burst of boot-time
    noise that has nothing to do with whether the LIVE pipeline is healthy),
    and sim_customer is the AI-test harness, not a real caller. Counting
    those would falsely block real customers from starting a call. Cheap —
    reads what call_llm() already writes on every attempt (including
    failures), no extra live probe request that could itself hang."""
    with ledger._connect() as con:
        row = con.execute(
            # ledger._utcnow() stores 'T'-separated ISO timestamps
            # ("...T16:18:33.10+00:00"); datetime('now', ...) produces a
            # space-separated one ("...16:18:33"). Comparing those as
            # strings is silently wrong ('T' > ' ' in ASCII, so every stored
            # row compares as "newer" than any threshold, no matter how old
            # it actually is) — strftime with a matching 'T' format avoids it.
            "SELECT COUNT(*) AS n FROM llm_calls "
            "WHERE error IS NOT NULL AND stage NOT IN ('warmup', 'sim_customer') "
            "AND created_at > strftime('%Y-%m-%dT%H:%M:%S', 'now', ?)",
            (f"-{int(minutes)} minutes",),
        ).fetchone()
    return row["n"] or 0


def call_list(limit: int = 50, include_empty: bool = False) -> list[dict]:
    """Recent calls, newest first — the operator's inbox view.

    Calls with no turns are page-load artifacts (a call_id is minted when the
    page opens), so they are hidden unless include_empty is set.
    """
    where = "" if include_empty else "WHERE c.turn_count > 0"
    with ledger._connect() as con:
        rows = con.execute(
            f"""
            SELECT c.id, c.started_at, c.ended_at, c.outcome, c.turn_count,
                   c.total_cost_usd, c.duration_ms, c.channel, c.category,
                   b.summary, b.caller_name, b.callback_phone, b.urgency, b.flagged
              FROM calls c
              LEFT JOIN briefings b ON b.call_id = c.id
              {where}
             ORDER BY c.started_at DESC
             LIMIT ?
            """,
            (limit,),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["jpy"] = round((d.get("total_cost_usd") or 0.0) * ledger.JPY_RATE, 2)
        out.append(d)
    return out


def call_detail(call_id: str) -> dict:
    """Everything recorded for one call: metadata, the conversation, the model
    trace and the handoff brief. Read-only — used by the call history viewer."""
    with ledger._connect() as con:
        call = con.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
        if call is None:
            return {}
        turns = con.execute(
            "SELECT turn_index, caller_text, agent_text, intent, confidence, "
            "escalated, created_at FROM turns WHERE call_id = ? "
            "ORDER BY turn_index, id",
            (call_id,),
        ).fetchall()
        trace = con.execute(
            "SELECT stage, requested_model, served_model, cost_usd, latency_ms, "
            "reasoning_tokens, status, attempt, turn_index FROM llm_calls "
            "WHERE call_id = ? ORDER BY id",
            (call_id,),
        ).fetchall()
        brief = con.execute(
            "SELECT * FROM briefings WHERE call_id = ?", (call_id,)
        ).fetchone()

    call_d = dict(call)
    call_d["jpy"] = round((call_d.get("total_cost_usd") or 0.0) * ledger.JPY_RATE, 2)
    return {
        "call": call_d,
        "turns": [dict(t) for t in turns],
        "trace": [dict(t) for t in trace],
        "briefing": dict(brief) if brief else None,
        "jpy_rate": ledger.JPY_RATE,
    }


_BOARD_COLUMNS = ("new", "processing", "archived")

_BOARD_ROW_SQL = """
SELECT c.id, c.started_at, c.ended_at, c.outcome, c.turn_count, c.review_status, c.category,
       b.summary, b.caller_name, b.callback_phone, b.urgency, b.flagged
  FROM calls c
  LEFT JOIN briefings b ON b.call_id = c.id
 WHERE c.ended_at IS NOT NULL AND c.turn_count > 0
 ORDER BY c.ended_at DESC
"""


def operator_board() -> dict:
    """Finished calls grouped into the operator board's three columns.

    Deliberately excludes every cost/price field (total_cost_usd, jpy,
    per-stage cost) — this view is for a human operator, not the cost demo.
    """
    with ledger._connect() as con:
        rows = [dict(r) for r in con.execute(_BOARD_ROW_SQL).fetchall()]
    board = {col: [] for col in _BOARD_COLUMNS}
    for r in rows:
        status = r.get("review_status") or "new"
        board[status if status in board else "new"].append(r)
    return board


def _range_bounds(col: str, start: str | None, end: str | None) -> tuple[list[str], list[str]]:
    """Build `col >= ?` / `col <= ?` conditions for an optional YYYY-MM-DD
    date range. Stored timestamps are UTC ISO8601 (see ledger._utcnow()); the
    picked dates are treated as UTC boundaries directly rather than
    converted from the browser's local timezone, which is an accepted
    simplification for this single-timezone demo."""
    conds, params = [], []
    if start:
        conds.append(f"{col} >= ?")
        params.append(f"{start}T00:00:00")
    if end:
        conds.append(f"{col} <= ?")
        params.append(f"{end}T23:59:59.999999")
    return conds, params


def stats(start: str | None = None, end: str | None = None, mode: str = "current") -> dict:
    """mode: "current" (default) restricts by_stage/reasoning_waste/totals.usd
    to each stage's currently-configured model (CURRENT_MODEL_BY_STAGE);
    "all" removes that restriction, matching the pre-toggle behavior. Invalid
    values normalize to "current". totals.calls and per_call are never
    filtered by mode — a call's true count/list shouldn't depend on which
    models happened to serve it."""
    mode = mode if mode in ("current", "all") else "current"
    call_conds, call_params = _range_bounds("started_at", start, end)
    llm_conds, llm_params = _range_bounds("created_at", start, end)
    where_calls = ("WHERE " + " AND ".join(call_conds)) if call_conds else ""
    and_llm = (" AND " + " AND ".join(llm_conds)) if llm_conds else ""
    current_sql, current_params = _current_model_filter() if mode == "current" else ("", [])

    with ledger._connect() as con:
        per_call = [
            dict(r) for r in con.execute(
                _PER_CALL.format(where=where_calls), (ledger.JPY_RATE, *call_params)
            ).fetchall()
        ]
        by_stage = [
            dict(r) for r in con.execute(
                _BY_STAGE.format(and_range=and_llm, current_filter=current_sql),
                (*llm_params, *current_params),
            ).fetchall()
        ]
        reasoning = [
            dict(r) for r in con.execute(
                _REASONING_WASTE.format(and_range=and_llm, current_filter=current_sql),
                (*llm_params, *current_params),
            ).fetchall()
        ]
        totals = dict(con.execute(_TOTALS.format(where=where_calls), call_params).fetchone())
        if mode == "current":
            row = con.execute(
                _CURRENT_TOTALS_USD.format(and_range=and_llm, current_filter=current_sql),
                (*llm_params, *current_params),
            ).fetchone()
            totals["usd"] = row["usd"] or 0.0
    totals["jpy"] = round((totals["usd"] or 0.0) * ledger.JPY_RATE, 2)
    return {
        "totals": totals,
        "per_call": per_call,
        "by_stage": by_stage,
        "reasoning_waste": reasoning,
        "jpy_rate": ledger.JPY_RATE,
        "range": {"start": start, "end": end},
        "mode": mode,
    }
