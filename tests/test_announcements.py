"""
Tests for app/announcements.py: CRUD, reorder, and stale-marking for the
pre-listen/closing announcement phrases. Audio generation itself needs a real
TTS call, so it's not covered here (same boundary as pipeline.regenerate_
closed_audio, which also has no live-call test) — these tests are the
metadata layer only.
"""

import pytest

from app import announcements, ledger


@pytest.fixture
def db(tmp_path):
    ledger.init_db(tmp_path / "test.db")
    return tmp_path / "test.db"


def test_add_phrase_and_list_by_slot(db):
    announcements.add_phrase("pre_listen", "この通話は録音されます")
    announcements.add_phrase("closing", "お電話ありがとうございました")
    assert len(announcements.list_phrases("pre_listen")) == 1
    assert len(announcements.list_phrases("closing")) == 1
    assert len(announcements.list_phrases()) == 2


def test_add_phrase_rejects_invalid_slot(db):
    assert announcements.add_phrase("mid_call", "text") is None


def test_add_phrase_rejects_empty_text(db):
    assert announcements.add_phrase("pre_listen", "   ") is None


def test_new_phrase_has_no_audio_yet(db):
    p = announcements.add_phrase("pre_listen", "text")
    assert p["audio_generated_at"] is None


def test_update_phrase_changes_text(db):
    p = announcements.add_phrase("pre_listen", "original")
    assert announcements.update_phrase(p["id"], "updated")
    assert announcements.list_phrases("pre_listen")[0]["text"] == "updated"


def test_update_phrase_marks_audio_stale(db):
    p = announcements.add_phrase("pre_listen", "original")
    with ledger._connect() as con:
        con.execute(
            "UPDATE announcement_phrases SET audio_generated_at = ? WHERE id = ?",
            ("2026-01-01T00:00:00", p["id"]),
        )
    announcements.update_phrase(p["id"], "changed text")
    assert announcements.list_phrases("pre_listen")[0]["audio_generated_at"] is None


def test_update_unknown_phrase_returns_false(db):
    assert not announcements.update_phrase("no-such-id", "x")


def test_delete_phrase(db):
    p = announcements.add_phrase("pre_listen", "text")
    assert announcements.delete_phrase(p["id"])
    assert announcements.list_phrases("pre_listen") == []


def test_delete_unknown_phrase_returns_false(db):
    assert not announcements.delete_phrase("no-such-id")


def test_sort_order_increments_per_slot(db):
    a = announcements.add_phrase("pre_listen", "first")
    b = announcements.add_phrase("pre_listen", "second")
    c = announcements.add_phrase("closing", "first in a different slot")
    assert a["sort_order"] == 0
    assert b["sort_order"] == 1
    assert c["sort_order"] == 0  # independent per-slot counter


def test_reorder_phrases(db):
    a = announcements.add_phrase("pre_listen", "A")
    b = announcements.add_phrase("pre_listen", "B")
    announcements.reorder_phrases("pre_listen", [b["id"], a["id"]])
    ordered = announcements.list_phrases("pre_listen")
    assert [p["text"] for p in ordered] == ["B", "A"]


def test_list_playable_excludes_phrases_without_generated_audio(db):
    announcements.add_phrase("pre_listen", "no audio yet")
    assert announcements.list_playable("pre_listen") == []
