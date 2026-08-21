"""
Tests for app/auth.py: account creation/login (accounts table, PBKDF2
hashing) and the in-memory session store backing /operator, /settings, call
history, and the simulator. Uses the same tmp_path + ledger.init_db()
fixture pattern as tests/test_settings.py, since accounts persist to the DB.
"""

import pytest
from fastapi import HTTPException

from app import auth, ledger


@pytest.fixture
def db(tmp_path):
    ledger.init_db(tmp_path / "test.db")
    auth._SESSIONS.clear()  # sessions are in-memory/module-global — isolate tests
    yield tmp_path / "test.db"
    auth._SESSIONS.clear()


# --- create_account ----------------------------------------------------------

def test_create_account_succeeds(db):
    account, error = auth.create_account("tanaka", "s3cret")
    assert error is None
    assert account["username"] == "tanaka"
    assert "password_hash" in account


def test_create_account_rejects_duplicate_username(db):
    auth.create_account("tanaka", "s3cret")
    account, error = auth.create_account("tanaka", "different-pw")
    assert account is None
    assert error == "taken"


def test_create_account_rejects_empty_username(db):
    account, error = auth.create_account("", "s3cret")
    assert account is None
    assert error == "invalid"


def test_create_account_rejects_short_password(db):
    account, error = auth.create_account("tanaka", "abc")
    assert account is None
    assert error == "invalid"


def test_create_account_strips_whitespace_from_username(db):
    account, _ = auth.create_account("  tanaka  ", "s3cret")
    assert account["username"] == "tanaka"


def test_two_different_accounts_get_different_salts_for_the_same_password(db):
    """Guards against a shared/fixed salt, which would make identical
    passwords produce identical stored hashes — a rainbow-table risk."""
    a1, _ = auth.create_account("tanaka", "samepassword")
    a2, _ = auth.create_account("suzuki", "samepassword")
    assert a1["salt"] != a2["salt"]
    assert a1["password_hash"] != a2["password_hash"]


# --- verify_credentials -------------------------------------------------------

def test_verify_credentials_accepts_correct_password(db):
    auth.create_account("tanaka", "s3cret")
    assert auth.verify_credentials("tanaka", "s3cret")


def test_verify_credentials_rejects_wrong_password(db):
    auth.create_account("tanaka", "s3cret")
    assert not auth.verify_credentials("tanaka", "wrong")


def test_verify_credentials_rejects_unknown_username(db):
    assert not auth.verify_credentials("no-such-user", "s3cret")


def test_verify_credentials_rejects_empty_input(db):
    auth.create_account("tanaka", "s3cret")
    assert not auth.verify_credentials("tanaka", "")
    assert not auth.verify_credentials("", "s3cret")


# --- sessions ------------------------------------------------------------------

def test_session_round_trip(db):
    token = auth.create_session("tanaka")
    assert auth.get_session_user(token) == "tanaka"


def test_unknown_session_token_returns_none(db):
    assert auth.get_session_user("not-a-real-token") is None


def test_none_session_token_returns_none(db):
    assert auth.get_session_user(None) is None


def test_destroy_session_revokes_it(db):
    token = auth.create_session("tanaka")
    auth.destroy_session(token)
    assert auth.get_session_user(token) is None


def test_destroy_unknown_session_does_not_raise(db):
    auth.destroy_session("not-a-real-token")  # no exception


def test_two_accounts_get_independent_sessions(db):
    token_a = auth.create_session("tanaka")
    token_b = auth.create_session("suzuki")
    assert auth.get_session_user(token_a) == "tanaka"
    assert auth.get_session_user(token_b) == "suzuki"
    auth.destroy_session(token_a)
    assert auth.get_session_user(token_a) is None
    assert auth.get_session_user(token_b) == "suzuki"  # unaffected


# --- require_auth dependency ---------------------------------------------------

class _FakeURL:
    pass


class _FakeRequest:
    def __init__(self, cookies):
        self.cookies = cookies


def test_require_auth_passes_with_valid_session(db, monkeypatch):
    # AUTH_ENABLED is temporarily False for the hackathon demo (app/auth.py)
    # — force it True here so this still exercises the real gating logic.
    monkeypatch.setattr(auth, "AUTH_ENABLED", True)
    token = auth.create_session("tanaka")
    assert auth.require_auth(_FakeRequest({auth.COOKIE_NAME: token})) == "tanaka"


def test_require_auth_rejects_missing_cookie(db, monkeypatch):
    monkeypatch.setattr(auth, "AUTH_ENABLED", True)
    with pytest.raises(HTTPException) as exc:
        auth.require_auth(_FakeRequest({}))
    assert exc.value.status_code == 401


def test_require_auth_rejects_invalid_token(db, monkeypatch):
    monkeypatch.setattr(auth, "AUTH_ENABLED", True)
    with pytest.raises(HTTPException) as exc:
        auth.require_auth(_FakeRequest({auth.COOKIE_NAME: "not-a-real-token"}))
    assert exc.value.status_code == 401


def test_require_auth_is_a_no_op_while_disabled_for_the_demo(db, monkeypatch):
    """AUTH_ENABLED = False (temporary, see app/auth.py) — require_auth() must
    not block requests while it's off, regardless of session state."""
    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    assert auth.require_auth(_FakeRequest({})) == "dev"
