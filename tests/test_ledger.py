"""
T-02 tests: the ledger writes exactly one row per attempt, on success AND
failure, with correct non-zero cost. The OpenAI client is fully stubbed — no
network, no API key needed.
"""

import pytest

from app import ledger, llm


# --- stubs ----------------------------------------------------------------

class FakeUsage:
    prompt_tokens = 144
    completion_tokens = 11
    completion_tokens_details = {"reasoning_tokens": 0}
    prompt_tokens_details = {"cached_tokens": 0}


class FakeResponse:
    def __init__(self, served_model):
        self.model = served_model
        self.usage = FakeUsage()
        self.choices = []


class _FakeCompletions:
    def __init__(self, response=None, exc=None):
        self._response, self._exc = response, exc

    def create(self, **kwargs):
        if self._exc is not None:
            raise self._exc
        return self._response


class FakeClient:
    """Mimics the OpenAI client surface call_llm touches."""
    def __init__(self, response=None, exc=None):
        self.chat = type("Chat", (), {"completions": _FakeCompletions(response, exc)})()


# --- fixtures -------------------------------------------------------------

@pytest.fixture
def db(tmp_path):
    ledger.init_db(tmp_path / "test.db")
    # Seed pricing for the REQUESTED model only. The stubbed response reports a
    # served model without the provider prefix, so this also exercises the
    # served -> requested fallback in compute_cost.
    with ledger._connect() as con:
        con.execute(
            """INSERT INTO pricing (model, prompt_per_million, completion_per_million,
                                    context_length, modalities, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            ("google/gemini-2.5-flash-lite", 0.10, 0.40, 1048576, "[]", "now"),
        )
    return tmp_path / "test.db"


def _count_llm_rows(call_id):
    with ledger._connect() as con:
        return con.execute(
            "SELECT COUNT(*) AS n FROM llm_calls WHERE call_id = ?", (call_id,)
        ).fetchone()["n"]


# --- tests ----------------------------------------------------------------

def test_success_writes_row_with_nonzero_cost(db):
    call_id = ledger.start_call()
    client = FakeClient(response=FakeResponse(served_model="gemini-2.5-flash-lite"))

    response, trace = llm.call_llm(
        "asr_intent", "google/gemini-2.5-flash-lite",
        call_id=call_id, turn_index=0, client=client,
        messages=[{"role": "user", "content": "hi"}],
    )

    assert response is not None
    assert trace["error"] is None
    assert trace["prompt_tokens"] == 144
    # 144/1e6*0.10 + 11/1e6*0.40  ->  ~1.88e-5, resolved via requested-model fallback
    assert trace["cost_usd"] == pytest.approx(1.88e-5, rel=1e-6)
    assert _count_llm_rows(call_id) == 1

    with ledger._connect() as con:
        row = con.execute(
            "SELECT * FROM llm_calls WHERE call_id = ?", (call_id,)
        ).fetchone()
    assert row["stage"] == "asr_intent"
    assert row["served_model"] == "gemini-2.5-flash-lite"
    assert row["status"] == 200
    assert row["error"] is None
    assert row["cost_usd"] > 0


def test_failure_writes_row_and_raises(db):
    call_id = ledger.start_call()
    client = FakeClient(exc=RuntimeError("boom"))

    with pytest.raises(RuntimeError):
        llm.call_llm(
            "reply", "google/gemini-2.5-flash-lite",
            call_id=call_id, turn_index=0, client=client,
            messages=[{"role": "user", "content": "hi"}],
        )

    assert _count_llm_rows(call_id) == 1
    with ledger._connect() as con:
        row = con.execute(
            "SELECT * FROM llm_calls WHERE call_id = ?", (call_id,)
        ).fetchone()
    assert row["error"] is not None
    assert "boom" in row["error"]
    assert row["cost_usd"] == 0.0
    assert row["attempt"] == 1


def test_fallback_retry_logs_two_attempts(db):
    """First model errors, fallback succeeds -> two rows, attempts 1 and 2."""
    call_id = ledger.start_call()

    # A client whose first create() raises and second succeeds.
    class FlakyCompletions:
        def __init__(self):
            self.calls = 0

        def create(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("first fails")
            return FakeResponse(served_model="gemini-2.5-flash-lite")

    client = FakeClient()
    client.chat.completions = FlakyCompletions()

    response, trace = llm.call_llm(
        "reply", "google/gemini-2.5-flash-lite",
        call_id=call_id, turn_index=0,
        fallback_model="google/gemini-2.5-flash-lite",
        client=client, messages=[{"role": "user", "content": "hi"}],
    )

    assert trace["attempt"] == 2
    assert trace["error"] is None
    assert _count_llm_rows(call_id) == 2
    with ledger._connect() as con:
        attempts = [r["attempt"] for r in con.execute(
            "SELECT attempt FROM llm_calls WHERE call_id = ? ORDER BY attempt", (call_id,)
        ).fetchall()]
    assert attempts == [1, 2]


def test_recompute_call_totals(db):
    call_id = ledger.start_call()
    client = FakeClient(response=FakeResponse(served_model="gemini-2.5-flash-lite"))
    llm.call_llm("asr_intent", "google/gemini-2.5-flash-lite",
                 call_id=call_id, turn_index=0, client=client,
                 messages=[{"role": "user", "content": "hi"}])
    llm.call_llm("reply", "google/gemini-2.5-flash-lite",
                 call_id=call_id, turn_index=0, client=client,
                 messages=[{"role": "user", "content": "hi"}])

    total = ledger.recompute_call_totals(call_id)
    assert total == pytest.approx(2 * 1.88e-5, rel=1e-6)
    with ledger._connect() as con:
        stored = con.execute(
            "SELECT total_cost_usd FROM calls WHERE id = ?", (call_id,)
        ).fetchone()["total_cost_usd"]
    assert stored == pytest.approx(total)
