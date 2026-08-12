"""
Tests for the deterministic parts of the handoff briefing: the urgency
keyword override and the no-caller-data guard. Pure functions — no mic, no
network, no LLM, no DB.
"""

from app.briefing import (
    _has_urgent_keywords,
    _no_data_brief,
    _resolve_callback_phone,
    _validate_category,
    _validate_urgency,
)


def test_urgent_keyword_today_detected():
    assert _has_urgent_keywords("今日中に来てもらえますか")


def test_urgent_keyword_damage_detected():
    assert _has_urgent_keywords("荷物が壊れていました")


def test_no_urgent_keywords_in_ordinary_text():
    assert not _has_urgent_keywords("来月の見積もりをお願いします")


def test_validate_urgency_passes_through_valid_values():
    assert _validate_urgency("high") == "high"
    assert _validate_urgency("low") == "low"


def test_validate_urgency_defaults_invalid_to_normal():
    assert _validate_urgency("urgent!!") == "normal"
    assert _validate_urgency(None) == "normal"
    assert _validate_urgency("") == "normal"


def test_no_data_brief_is_distinct_from_low():
    brief = _no_data_brief("call-123")
    assert brief["urgency"] == "none"
    assert brief["status"] == "no_data"
    assert brief["summary"]
    assert brief["category"] is None


def test_validate_category_passes_through_valid_values():
    assert _validate_category("苦情") == "苦情"
    assert _validate_category("予約変更") == "予約変更"
    assert _validate_category("キャンセル") == "キャンセル"


def test_validate_category_defaults_invalid_to_other():
    assert _validate_category("何かのカテゴリ") == "その他"
    assert _validate_category(None) == "その他"
    assert _validate_category("") == "その他"


# --- callback_phone source of truth ----------------------------------------
# agent_text is masked before it hits the DB, so the briefing LLM's own guess
# is unreliable once it's reading back a masked transcript. The raw,
# in-memory slot the pipeline tracked during the call must win whenever it's
# available.

def test_prefers_live_slot_over_llm_guess():
    live_state = {"slots": {"phone": "090-1234-5678"}}
    assert _resolve_callback_phone(live_state, "090-****-5678") == "090-1234-5678"


def test_falls_back_to_llm_guess_when_state_is_gone():
    assert _resolve_callback_phone(None, "090-1234-5678") == "090-1234-5678"


def test_falls_back_to_llm_guess_when_slot_never_captured():
    live_state = {"slots": {"phone": None}}
    assert _resolve_callback_phone(live_state, "090-1234-5678") == "090-1234-5678"


def test_returns_none_when_nothing_is_available():
    assert _resolve_callback_phone(None, None) is None
