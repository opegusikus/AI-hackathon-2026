"""
Regression test for a real bug: recent_error_count()'s SQL originally compared
stored 'T'-separated ISO timestamps against datetime('now', ...)'s
space-separated output. Since 'T' > ' ' in ASCII, every stored row compared as
"newer" than any threshold regardless of actual age — the health check was
silently counting all-time errors, not recent ones, and reported "degraded"
off a 5-hour-old error.
"""

from datetime import datetime, timedelta, timezone

import pytest

from app import analytics, ledger


@pytest.fixture
def db(tmp_path):
    ledger.init_db(tmp_path / "test.db")
    return tmp_path / "test.db"


def _insert_llm_call(minutes_ago: float, error: str | None, stage: str = "reply"):
    # Match ledger._utcnow()'s exact format ('T'-separated ISO, not SQLite's
    # datetime()'s space-separated one) — using the wrong format here would
    # test the fix against data that doesn't look like what production
    # actually stores, silently defeating the point of the regression test.
    created_at = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    with ledger._connect() as con:
        con.execute(
            """INSERT INTO llm_calls (call_id, stage, requested_model, error, created_at)
               VALUES (?, ?, 'google/gemini-2.5-flash-lite', ?, ?)""",
            (None, stage, error, created_at),
        )


def test_ignores_errors_older_than_the_window(db):
    _insert_llm_call(minutes_ago=300, error="APITimeoutError: old failure")  # 5 hours ago
    assert analytics.recent_error_count(minutes=5) == 0


def test_counts_errors_inside_the_window(db):
    _insert_llm_call(minutes_ago=1, error="APITimeoutError: recent failure")
    assert analytics.recent_error_count(minutes=5) == 1


def test_ignores_successful_calls(db):
    _insert_llm_call(minutes_ago=1, error=None)
    assert analytics.recent_error_count(minutes=5) == 0


def test_mixed_old_and_recent(db):
    _insert_llm_call(minutes_ago=300, error="old")
    _insert_llm_call(minutes_ago=2, error="recent 1")
    _insert_llm_call(minutes_ago=1, error="recent 2")
    assert analytics.recent_error_count(minutes=5) == 2


# --- warmup/sim_customer exclusion -------------------------------------------
# Real incident: every server restart re-runs warmup, so a dev restarting
# several times while iterating generates a burst of boot-time-only errors
# that have nothing to do with whether the LIVE pipeline is healthy — this
# was falsely tripping "degraded" and blocking real customers from starting
# a call, even though warmup errors say nothing about the transcribe/reply/
# tts stages a real call actually goes through.

def test_ignores_warmup_errors(db):
    for _ in range(5):
        _insert_llm_call(minutes_ago=1, error="InternalServerError: warmup failed", stage="warmup")
    assert analytics.recent_error_count(minutes=5) == 0


def test_ignores_sim_customer_errors(db):
    _insert_llm_call(minutes_ago=1, error="RuntimeError: test harness failure", stage="sim_customer")
    assert analytics.recent_error_count(minutes=5) == 0


def test_counts_real_stage_errors_alongside_ignored_ones(db):
    _insert_llm_call(minutes_ago=1, error="warmup noise", stage="warmup")
    _insert_llm_call(minutes_ago=1, error="a real transcribe failure", stage="transcribe")
    assert analytics.recent_error_count(minutes=5) == 1


# --- stats() date-range filtering ---------------------------------------------

def _insert_call(call_id: str, started_at: str, cost_usd: float = 1.0):
    with ledger._connect() as con:
        con.execute(
            """INSERT INTO calls (id, started_at, channel, turn_count, total_cost_usd)
               VALUES (?, ?, 'browser', 1, ?)""",
            (call_id, started_at, cost_usd),
        )
        con.execute(
            """INSERT INTO llm_calls (call_id, stage, requested_model, cost_usd, created_at)
               VALUES (?, 'reply', 'google/gemini-2.5-flash-lite', ?, ?)""",
            (call_id, cost_usd, started_at),
        )


def test_stats_with_no_range_includes_everything(db):
    _insert_call("old", "2026-01-01T10:00:00+00:00")
    _insert_call("new", "2026-06-01T10:00:00+00:00")
    result = analytics.stats()
    assert result["totals"]["calls"] == 2
    assert result["range"] == {"start": None, "end": None}


def test_stats_start_bound_excludes_earlier_calls(db):
    _insert_call("old", "2026-01-01T10:00:00+00:00")
    _insert_call("new", "2026-06-01T10:00:00+00:00")
    result = analytics.stats(start="2026-03-01")
    assert result["totals"]["calls"] == 1
    assert [c["id"] for c in result["per_call"]] == ["new"]


def test_stats_end_bound_excludes_later_calls(db):
    _insert_call("old", "2026-01-01T10:00:00+00:00")
    _insert_call("new", "2026-06-01T10:00:00+00:00")
    result = analytics.stats(end="2026-03-01")
    assert result["totals"]["calls"] == 1
    assert [c["id"] for c in result["per_call"]] == ["old"]


def test_stats_range_includes_the_boundary_day(db):
    _insert_call("boundary", "2026-03-01T23:00:00+00:00")
    result = analytics.stats(start="2026-03-01", end="2026-03-01")
    assert result["totals"]["calls"] == 1


def test_stats_range_with_no_matching_calls_is_empty_not_an_error(db):
    _insert_call("only", "2026-06-01T10:00:00+00:00")
    result = analytics.stats(start="2020-01-01", end="2020-01-02")
    assert result["totals"]["calls"] == 0
    assert result["per_call"] == []
    assert result["by_stage"] == []


def test_stats_range_also_filters_by_stage_breakdown(db):
    _insert_call("old", "2026-01-01T10:00:00+00:00")
    _insert_call("new", "2026-06-01T10:00:00+00:00")
    result = analytics.stats(start="2026-03-01")
    assert len(result["by_stage"]) == 1
    assert result["by_stage"][0]["calls"] == 1
