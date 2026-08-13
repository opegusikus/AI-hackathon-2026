"""
Tests for app/settings.py: the company-info/business-hours/FAQ store behind
the settings page. CRUD roundtrips use a real tmp DB (same fixture pattern as
test_ledger.py); hours_cover() is pure and tested without touching the DB or
the real clock at all.
"""

import pytest

from app import ledger, settings


@pytest.fixture
def db(tmp_path):
    ledger.init_db(tmp_path / "test.db")
    return tmp_path / "test.db"


# --- key/value settings -----------------------------------------------------

def test_get_all_returns_defaults_when_nothing_stored(db):
    out = settings.get_all()
    assert out["company_name"]  # has a sane non-empty default
    assert out["tts_voice"] == "alloy"


def test_set_many_persists_and_overrides_defaults(db):
    settings.set_many({"company_name": "テスト運送", "service_area": "福岡県"})
    out = settings.get_all()
    assert out["company_name"] == "テスト運送"
    assert out["service_area"] == "福岡県"


def test_set_many_ignores_unknown_keys(db):
    settings.set_many({"not_a_real_setting": "x"})
    with ledger._connect() as con:
        row = con.execute("SELECT * FROM settings WHERE key = ?", ("not_a_real_setting",)).fetchone()
    assert row is None


def test_set_many_rejects_invalid_voice(db):
    settings.set_many({"tts_voice": "not-a-real-voice"})
    assert settings.get("tts_voice") == "alloy"  # unchanged, invalid write ignored


def test_set_many_accepts_valid_voice(db):
    settings.set_many({"tts_voice": "nova"})
    assert settings.get("tts_voice") == "nova"


def test_get_single_key_falls_back_to_default(db):
    assert settings.get("service_area") == "熊本県内"


# --- business hours ----------------------------------------------------------

def test_business_hours_default_all_open_9_to_18(db):
    hours = settings.get_business_hours()
    assert len(hours) == 7
    assert all(not h["is_closed"] for h in hours)
    assert all(h["open_time"] == "09:00" and h["close_time"] == "18:00" for h in hours)


def test_set_business_hours_roundtrips(db):
    settings.set_business_hours([
        {"weekday": 6, "is_closed": True, "open_time": None, "close_time": None},
    ])
    hours = settings.get_business_hours()
    sunday = next(h for h in hours if h["weekday"] == 6)
    assert sunday["is_closed"]
    # untouched weekdays keep their default
    monday = next(h for h in hours if h["weekday"] == 0)
    assert not monday["is_closed"]


# --- hours_cover (pure, no clock/DB dependency) -----------------------------

def _hours(weekday, is_closed=False, open_time="09:00", close_time="18:00"):
    return [{"weekday": weekday, "is_closed": is_closed, "open_time": open_time, "close_time": close_time}]


def test_hours_cover_inside_window():
    assert settings.hours_cover(_hours(0), weekday=0, hhmm="12:00")


def test_hours_cover_before_open():
    assert not settings.hours_cover(_hours(0), weekday=0, hhmm="08:59")


def test_hours_cover_at_close_is_not_covered():
    assert not settings.hours_cover(_hours(0), weekday=0, hhmm="18:00")


def test_hours_cover_closed_day():
    assert not settings.hours_cover(_hours(0, is_closed=True), weekday=0, hhmm="12:00")


def test_hours_cover_missing_weekday_defaults_closed():
    assert not settings.hours_cover(_hours(0), weekday=6, hhmm="12:00")


# --- labeled contacts (phone / address) --------------------------------------

def test_add_contact_and_list_by_type(db):
    settings.add_contact("phone", "問い合わせ用", "096-000-0000")
    settings.add_contact("phone", "契約者様サポート", "096-111-1111")
    settings.add_contact("address", "本社", "熊本市...")
    phones = settings.list_contacts("phone")
    addresses = settings.list_contacts("address")
    assert len(phones) == 2
    assert len(addresses) == 1
    assert phones[0]["label"] == "問い合わせ用"


def test_add_contact_rejects_invalid_type(db):
    assert settings.add_contact("fax", "代表", "096-000-0000") is None


def test_add_contact_rejects_empty_label_or_value(db):
    assert settings.add_contact("phone", "", "096-000-0000") is None
    assert settings.add_contact("phone", "代表", "") is None


def test_update_contact(db):
    c = settings.add_contact("phone", "代表", "096-000-0000")
    assert settings.update_contact(c["id"], "代表（新）", "096-999-9999")
    updated = settings.list_contacts("phone")[0]
    assert updated["label"] == "代表（新）"
    assert updated["value"] == "096-999-9999"


def test_update_unknown_contact_returns_false(db):
    assert not settings.update_contact("no-such-id", "x", "y")


def test_delete_contact(db):
    c = settings.add_contact("phone", "代表", "096-000-0000")
    assert settings.delete_contact(c["id"])
    assert settings.list_contacts("phone") == []


def test_migrates_old_flat_phone_and_address_once(db):
    settings.set_many({})  # no-op, just establishing the settings table exists
    with ledger._connect() as con:
        con.execute("INSERT INTO settings (key, value) VALUES ('company_phone', '096-123-4567')")
        con.execute("INSERT INTO settings (key, value) VALUES ('company_address', '熊本市中央区')")
    contacts = settings.list_contacts()
    phone = next(c for c in contacts if c["type"] == "phone")
    address = next(c for c in contacts if c["type"] == "address")
    assert phone["value"] == "096-123-4567"
    assert address["value"] == "熊本市中央区"


# --- irregular holidays -------------------------------------------------------

def test_add_and_list_holiday(db):
    settings.add_holiday("2026-08-20", "システムメンテナンス")
    holidays = settings.list_holidays()
    assert len(holidays) == 1
    assert holidays[0]["date"] == "2026-08-20"
    assert holidays[0]["is_closed"] == 1


def test_add_holiday_upserts_on_same_date(db):
    settings.add_holiday("2026-08-20", "第一版")
    settings.add_holiday("2026-08-20", "第二版")
    holidays = settings.list_holidays()
    assert len(holidays) == 1
    assert holidays[0]["label"] == "第二版"


def test_delete_holiday(db):
    settings.add_holiday("2026-08-20", "x")
    assert settings.delete_holiday("2026-08-20")
    assert settings.list_holidays() == []


def test_delete_unknown_holiday_returns_false(db):
    assert not settings.delete_holiday("2099-01-01")


# --- resolve_open: date override beats the weekly pattern -------------------

def _holiday(date, is_closed=True):
    return [{"date": date, "label": "", "is_closed": is_closed}]


def test_resolve_open_holiday_override_closes_an_otherwise_open_day():
    hours = _hours(0)  # Monday, normally open 9-18
    assert not settings.resolve_open(hours, _holiday("2026-08-17", is_closed=True),
                                      date="2026-08-17", weekday=0, hhmm="12:00")


def test_resolve_open_holiday_override_opens_an_otherwise_closed_day():
    hours = _hours(6, is_closed=True)  # Sunday, normally closed
    assert settings.resolve_open(hours, _holiday("2026-08-16", is_closed=False),
                                  date="2026-08-16", weekday=6, hhmm="12:00")


def test_resolve_open_falls_back_to_weekly_hours_when_no_override():
    hours = _hours(0)
    assert settings.resolve_open(hours, [], date="2026-08-17", weekday=0, hhmm="12:00")


def test_resolve_open_ignores_override_for_a_different_date():
    hours = _hours(0)
    assert settings.resolve_open(hours, _holiday("2026-08-18", is_closed=True),
                                  date="2026-08-17", weekday=0, hhmm="12:00")
