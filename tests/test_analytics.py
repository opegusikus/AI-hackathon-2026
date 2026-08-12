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


def _insert_llm_call(minutes_ago: float, error: str | None):
    # Match ledger._utcnow()'s exact format ('T'-separated ISO, not SQLite's
    # datetime()'s space-separated one) — using the wrong format here would
    # test the fix against data that doesn't look like what production
    # actually stores, silently defeating the point of the regression test.
    created_at = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    with ledger._connect() as con:
        con.execute(
            """INSERT INTO llm_calls (call_id, stage, requested_model, error, created_at)
               VALUES (?, 'reply', 'google/gemini-2.5-flash-lite', ?, ?)""",
            (None, error, created_at),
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
