"""
Tests for the escalation info-gathering prompt logic (`_escalation_note`).
Pure function — no mic, no network, no LLM.

Guards the four bugs seen on a real call: multi-turn slog, thanking for
information never received, asking for the wrong person's phone number, and
re-asking for slots already collected.
"""

from app.pipeline import (
    END_CALL_MESSAGE,
    NAME_FALLBACK_QUESTION,
    _ensure_name_ask,
    _escalation_note,
    _extract_json,
    init_state,
    peek_state,
)

NAME = "お名前"
PHONE = "お客様のお電話番号"
DATE = "ご希望の新しい日程"
WRONG_PHONE = "担当者様のお電話番号"


def note(slots, intent="other"):
    return _escalation_note({"slots": slots}, intent)


# --- one-shot collection on the first escalation turn ---------------------

def test_first_turn_asks_for_everything_at_once():
    n = note({})
    assert NAME in n and PHONE in n
    assert "まとめて" in n          # one-shot, not one-at-a-time
    assert "一度に" not in n or "まとめて一度に" in n


def test_first_turn_reschedule_also_asks_for_the_date():
    n = note({}, intent="reschedule")
    assert NAME in n and PHONE in n and DATE in n


# --- only ask for what is still missing -----------------------------------

def test_missing_phone_only_does_not_reask_name():
    n = note({"name": "田中"})
    assert PHONE in n
    assert NAME not in n
    assert "まとめて" not in n      # partial state -> targeted single question


def test_missing_name_only_does_not_reask_phone():
    n = note({"phone": "090-1234-5678"})
    assert NAME in n
    assert "取得済みの項目は再度尋ねず" in n


def test_all_slots_collected_stops_asking():
    n = note({"name": "田中", "phone": "090-1234-5678"})
    assert "すべて取得済み" in n
    assert "二度尋ねない" in n
    assert NAME not in n and PHONE not in n


def test_reschedule_date_still_needed_when_name_and_phone_known():
    n = note({"name": "田中", "phone": "090-1234-5678"}, intent="reschedule")
    assert DATE in n
    assert NAME not in n


# --- the two wording bugs -------------------------------------------------

def test_never_asks_for_the_staff_members_number():
    for slots in ({}, {"name": "田中"}, {"phone": "090-1234-5678"}):
        assert WRONG_PHONE not in note(slots)


def test_says_obtained_not_merely_asked():
    """The old wording ('not yet ASKED') made the model tick items off after a
    single ask, thanking callers for info they never gave."""
    n = note({})
    assert "取得できていない" in n
    assert "伺っていない" not in n
    assert "取得済みとして扱わないでください" in n


# --- deterministic name-ask fallback (_ensure_name_ask) --------------------
# Guards a real call where the reply LLM answered the caller's tangential
# questions for 6 turns straight and never once asked for a name, despite
# _escalation_note() correctly instructing it to every turn.

def fresh_state():
    return {"slots": {"name": None, "phone": None, "date": None}}


def test_does_not_fire_before_threshold():
    state = fresh_state()
    reply = _ensure_name_ask(state, "承知いたしました。", escalated=True, blocked=False)
    assert reply == "承知いたしました。"


def test_fires_once_threshold_reached():
    state = fresh_state()
    _ensure_name_ask(state, "承知いたしました。", escalated=True, blocked=False)
    reply = _ensure_name_ask(state, "かしこまりました。", escalated=True, blocked=False)
    assert NAME_FALLBACK_QUESTION in reply


def test_does_not_double_ask_if_model_already_asked():
    state = fresh_state()
    state["missing_name_turns"] = 5
    reply = _ensure_name_ask(state, "お名前を伺ってもよろしいでしょうか。", escalated=True, blocked=False)
    assert reply == "お名前を伺ってもよろしいでしょうか。"


def test_resets_once_name_is_captured():
    state = fresh_state()
    _ensure_name_ask(state, "承知いたしました。", escalated=True, blocked=False)
    state["slots"]["name"] = "田中"
    _ensure_name_ask(state, "田中様、承知いたしました。", escalated=True, blocked=False)
    assert state["missing_name_turns"] == 0


def test_skips_blocked_turns():
    state = fresh_state()
    state["missing_name_turns"] = 5
    reply = _ensure_name_ask(state, "その内容にはお答えできません。", escalated=True, blocked=True)
    assert reply == "その内容にはお答えできません。"


def test_skips_non_escalated_turns():
    state = fresh_state()
    state["missing_name_turns"] = 5
    reply = _ensure_name_ask(state, "はい、承知いたしました。", escalated=False, blocked=False)
    assert reply == "はい、承知いたしました。"


# --- peek_state (used by briefing.py to read the raw phone slot) ----------
# Must never fabricate state for a call it doesn't know about — briefing.py
# relies on None meaning "no live state, fall back to the LLM's guess".

def test_peek_state_returns_none_for_unknown_call():
    assert peek_state("no-such-call-id") is None


def test_peek_state_does_not_create_state():
    peek_state("another-unknown-call-id")
    assert peek_state("another-unknown-call-id") is None


def test_peek_state_returns_the_real_state_once_initialized():
    init_state("known-call-id")
    state = peek_state("known-call-id")
    assert state is not None
    assert state["call_id"] == "known-call-id"


# --- wants_to_end: caller explicitly asks to stop dealing with the AI ------
# process_turn() itself isn't unit-testable without mocking a real LLM call,
# so these cover the two pieces that are pure: the JSON field _classify()
# parses out of the model response, and the fixed goodbye message it triggers
# (which must never re-ask for anything the caller just declined to give).

def test_extract_json_parses_wants_to_end_true():
    data = _extract_json('{"intent": "other", "wants_to_end": true, "confidence": 0.9}')
    assert data["wants_to_end"] is True


def test_extract_json_parses_wants_to_end_false():
    data = _extract_json('{"intent": "other", "wants_to_end": false, "confidence": 0.9}')
    assert data["wants_to_end"] is False


def test_extract_json_tolerates_markdown_fence_around_wants_to_end():
    data = _extract_json('```json\n{"intent": "other", "wants_to_end": true}\n```')
    assert data["wants_to_end"] is True


def test_extract_json_defaults_missing_wants_to_end_via_get():
    # _classify() reads this with .get("wants_to_end", False) — confirm a
    # response that omits the key entirely still parses cleanly.
    data = _extract_json('{"intent": "other", "confidence": 0.5}')
    assert data.get("wants_to_end", False) is False


def test_end_call_message_does_not_ask_for_name_or_phone():
    # The whole point of END_CALL_MESSAGE is to close out gracefully without
    # re-requesting info the caller just declined to give — if this ever
    # regresses to include a question, _ensure_name_ask's bypass is pointless.
    assert "名前" not in END_CALL_MESSAGE
    assert "電話番号" not in END_CALL_MESSAGE


def test_end_call_message_is_not_a_question():
    assert "?" not in END_CALL_MESSAGE and "？" not in END_CALL_MESSAGE
