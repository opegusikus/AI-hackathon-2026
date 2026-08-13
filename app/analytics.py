"""
Slide-ready queries over the ledger. Exposed at GET /api/stats and rendered on
the demo page. SQL mirrors 02_DATA_MODEL.md.
"""

from app import ledger

_PER_CALL = """
SELECT id, turn_count, outcome,
       ROUND(total_cost_usd, 6)         AS usd,
       ROUND(total_cost_usd * ?, 2)     AS jpy
FROM calls ORDER BY started_at DESC LIMIT 20
"""

_BY_STAGE = """
SELECT stage, served_model, COUNT(*) AS calls,
       SUM(prompt_tokens) AS in_tok, SUM(completion_tokens) AS out_tok,
       ROUND(SUM(cost_usd), 6) AS usd,
       ROUND(AVG(latency_ms))  AS avg_ms
FROM llm_calls WHERE stage NOT IN ('warmup', 'sim_customer')
GROUP BY stage, served_model ORDER BY usd DESC
"""

_REASONING_WASTE = """
SELECT stage, served_model,
       SUM(reasoning_tokens)  AS reasoning,
       SUM(completion_tokens) AS total_out,
       ROUND(100.0 * SUM(reasoning_tokens) / NULLIF(SUM(completion_tokens), 0), 1) AS pct
FROM llm_calls WHERE stage NOT IN ('warmup', 'sim_customer')
GROUP BY stage, served_model ORDER BY reasoning DESC
"""

_TOTALS = """
SELECT COUNT(*) AS calls, COALESCE(SUM(total_cost_usd), 0) AS usd
FROM calls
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


def stats() -> dict:
    with ledger._connect() as con:
        per_call = [dict(r) for r in con.execute(_PER_CALL, (ledger.JPY_RATE,)).fetchall()]
        by_stage = [dict(r) for r in con.execute(_BY_STAGE).fetchall()]
        reasoning = [dict(r) for r in con.execute(_REASONING_WASTE).fetchall()]
        totals = dict(con.execute(_TOTALS).fetchone())
    totals["jpy"] = round((totals["usd"] or 0.0) * ledger.JPY_RATE, 2)
    return {
        "totals": totals,
        "per_call": per_call,
        "by_stage": by_stage,
        "reasoning_waste": reasoning,
        "jpy_rate": ledger.JPY_RATE,
    }
