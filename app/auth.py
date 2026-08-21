"""
Staff login gating /operator, /settings, call history, and the simulator
once an instance is reachable from the public internet (see DEPLOY.md).
Multiple named accounts, no roles/permissions — every account has identical
access, this just distinguishes who's logged in. Registration is
deliberately open to anyone at /register, with no invite/approval step —
an accepted tradeoff for a "very simple" login, documented in DEPLOY.md, not
an oversight.

Session cookie, not HTTP Basic: a real login screen needs an actual
redirect-to-/login experience, which a Basic Auth 401 can't give you.
Sessions are an in-memory dict — dies with the process, same tradeoff
already accepted for pipeline._STATE and telephony._PENDING. Accounts
themselves persist in the `accounts` table (db/schema.sql).

Must NOT gate: the static file mount (Twilio's <Play> verb fetches audio
clips via plain unauthenticated GET) or the Twilio webhook routes (already
gated by request-signature validation). See app/main.py for exactly which
routes carry this dependency.
"""

import hashlib
import os
import secrets
import sqlite3
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException, Request

from app import ledger

COOKIE_NAME = "tsunagi_session"
MIN_PASSWORD_LEN = 4
_PBKDF2_ITERATIONS = 200_000

# TEMPORARY: login/registration gating disabled for local hackathon demo work.
# require_auth() below becomes a no-op and app/main.py's /operator + /settings
# page routes skip their redirect-to-/login check while this is False — see
# both call sites. Nothing else changed: /login, /register, and all account
# logic still work normally if visited directly. Flip back to True before
# this instance is ever reachable from the public internet (see DEPLOY.md).
AUTH_ENABLED = False

# token -> username. Per-process, dies on restart — logging back in is cheap.
_SESSIONS: dict[str, str] = {}


def _hash_password(password: str, salt_hex: str) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), _PBKDF2_ITERATIONS,
    ).hex()


def create_account(username: str, password: str) -> tuple[dict | None, str | None]:
    """Returns (account, None) on success, or (None, reason) where reason is
    "invalid" (empty username, or password under MIN_PASSWORD_LEN) or
    "taken" (username already exists) — the caller needs to tell these
    apart to show a useful message, not just "something went wrong"."""
    username = (username or "").strip()
    if not username or not password or len(password) < MIN_PASSWORD_LEN:
        return None, "invalid"
    salt = secrets.token_hex(16)
    account = {
        "id": str(uuid.uuid4()),
        "username": username,
        "password_hash": _hash_password(password, salt),
        "salt": salt,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        with ledger._connect() as con:
            con.execute(
                "INSERT INTO accounts (id, username, password_hash, salt, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (account["id"], account["username"], account["password_hash"],
                 account["salt"], account["created_at"]),
            )
    except sqlite3.IntegrityError:
        return None, "taken"
    return account, None


def verify_credentials(username: str, password: str) -> bool:
    if not username or not password:
        return False
    with ledger._connect() as con:
        row = con.execute(
            "SELECT password_hash, salt FROM accounts WHERE username = ?", (username,),
        ).fetchone()
    if row is None:
        return False
    computed = _hash_password(password, row["salt"])
    return secrets.compare_digest(computed, row["password_hash"])


def create_session(username: str) -> str:
    token = secrets.token_urlsafe(32)
    _SESSIONS[token] = username
    return token


def get_session_user(token: str | None) -> str | None:
    if not token:
        return None
    return _SESSIONS.get(token)


def destroy_session(token: str | None) -> None:
    if token:
        _SESSIONS.pop(token, None)


def set_session_cookie(response, token: str) -> None:
    response.set_cookie(
        COOKIE_NAME, token, httponly=True, samesite="lax",
        secure=os.environ.get("PUBLIC_BASE_URL", "").startswith("https://"),
    )


def clear_session_cookie(response) -> None:
    response.delete_cookie(COOKIE_NAME)


def require_auth(request: Request) -> str:
    """Dependency for API routes: 401 on a missing/invalid session. Page
    routes (/operator, /settings) don't use this — they check
    get_session_user() directly so they can redirect to /login instead."""
    if not AUTH_ENABLED:  # see AUTH_ENABLED above
        return "dev"
    username = get_session_user(request.cookies.get(COOKIE_NAME))
    if not username:
        raise HTTPException(status_code=401, detail="Unauthorized")
    return username
