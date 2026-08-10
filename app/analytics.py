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
FROM llm_calls WHERE stage != 'warmup'
GROUP BY stage, served_model ORDER BY usd DESC
"""

_REASONING_WASTE = """
SELECT stage, served_model,
       SUM(reasoning_tokens)  AS reasoning,
       SUM(completion_tokens) AS total_out,
       ROUND(100.0 * SUM(reasoning_tokens) / NULLIF(SUM(completion_tokens), 0), 1) AS pct
FROM llm_calls WHERE stage != 'warmup'
GROUP BY stage, served_model ORDER BY reasoning DESC
"""

_TOTALS = """
SELECT COUNT(*) AS calls, COALESCE(SUM(total_cost_usd), 0) AS usd
FROM calls
"""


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
