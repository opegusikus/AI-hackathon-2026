"""
Editable configuration: company info, per-weekday business hours, TTS voice,
and a supplementary "additional AI notes" field. Read fresh on every use —
cheap DB reads, no cache-invalidation bugs to worry about.

Deliberately NOT here: the core prompts (REPLY_SYSTEM's safety rules, the
guard prompt, the briefing prompt). Only a clearly-delimited "additional
rules" block is settings-editable — see pipeline.py's _build_reply_system().
Exposing the full prompt as a free-text field would risk a non-engineer
silently undoing real bug fixes (the phone-ownership wording, the
irreversible-action constraint, the anti-injection framing).
"""

import uuid
from datetime import datetime, timedelta, timezone

from app import ledger

_DEFAULTS = {
    "company_name": "つなぎ引越しセンター",
    "service_area": "熊本県内",
    "additional_ai_notes": "",
    "tts_voice": "alloy",
}

# The standard OpenAI TTS voice set — gpt-4o-mini-tts is an OpenAI model
# proxied through OrcaRouter, and only "alloy" has actually been verified
# live in this project; the rest are offered on the strength of being the
# documented standard set for this exact model family, not independently
# confirmed against OrcaRouter.
VALID_VOICES = ("alloy", "echo", "fable", "onyx", "nova", "shimmer")

WEEKDAY_LABELS = ("月", "火", "水", "木", "金", "土", "日")  # date.weekday(): Mon=0..Sun=6
_JST = timezone(timedelta(hours=9))


def get_all() -> dict:
    with ledger._connect() as con:
        rows = con.execute("SELECT key, value FROM settings").fetchall()
    out = dict(_DEFAULTS)
    out.update({r["key"]: r["value"] for r in rows if r["value"] is not None})
    return out


def get(key: str, default=None):
    with ledger._connect() as con:
        row = con.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is not None and row["value"] is not None:
        return row["value"]
    return _DEFAULTS.get(key, default)


def set_many(values: dict) -> None:
    """Ignores unknown keys rather than silently storing garbage the rest of
    the app never reads. tts_voice is validated against VALID_VOICES."""
    with ledger._connect() as con:
        for k, v in values.items():
            if k not in _DEFAULTS:
                continue
            if k == "tts_voice" and v not in VALID_VOICES:
                continue
            con.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, v),
            )


# --- labeled phone numbers / addresses -------------------------------------

_VALID_CONTACT_TYPES = ("phone", "address")


def _migrate_flat_contacts_if_empty() -> None:
    """One-time move of the old flat settings.company_phone/company_address
    keys into company_contacts, the first time that table is empty. Mirrors
    faq.py's YAML migration — after this, the flat keys (if any linger from
    an old DB) are simply never read again."""
    with ledger._connect() as con:
        n = con.execute("SELECT COUNT(*) AS n FROM company_contacts").fetchone()["n"]
        if n > 0:
            return
        old = {r["key"]: r["value"] for r in con.execute(
            "SELECT key, value FROM settings WHERE key IN ('company_phone', 'company_address')"
        ).fetchall()}
        if old.get("company_phone"):
            con.execute(
                "INSERT INTO company_contacts (id, type, label, value, sort_order) VALUES (?, 'phone', '代表', ?, 0)",
                (str(uuid.uuid4()), old["company_phone"]),
            )
        if old.get("company_address"):
            con.execute(
                "INSERT INTO company_contacts (id, type, label, value, sort_order) VALUES (?, 'address', '本社', ?, 0)",
                (str(uuid.uuid4()), old["company_address"]),
            )


def list_contacts(contact_type: str | None = None) -> list[dict]:
    _migrate_flat_contacts_if_empty()
    with ledger._connect() as con:
        if contact_type:
            rows = con.execute(
                "SELECT * FROM company_contacts WHERE type = ? ORDER BY sort_order, rowid", (contact_type,)
            ).fetchall()
        else:
            rows = con.execute("SELECT * FROM company_contacts ORDER BY type, sort_order, rowid").fetchall()
    return [dict(r) for r in rows]


def add_contact(contact_type: str, label: str, value: str) -> dict | None:
    if contact_type not in _VALID_CONTACT_TYPES or not label or not value:
        return None
    contact_id = str(uuid.uuid4())
    with ledger._connect() as con:
        n = con.execute(
            "SELECT COUNT(*) AS n FROM company_contacts WHERE type = ?", (contact_type,)
        ).fetchone()["n"]
        con.execute(
            "INSERT INTO company_contacts (id, type, label, value, sort_order) VALUES (?, ?, ?, ?, ?)",
            (contact_id, contact_type, label, value, n),
        )
    return {"id": contact_id, "type": contact_type, "label": label, "value": value, "sort_order": n}


def update_contact(contact_id: str, label: str, value: str) -> bool:
    with ledger._connect() as con:
        cur = con.execute(
            "UPDATE company_contacts SET label = ?, value = ? WHERE id = ?", (label, value, contact_id)
        )
        return cur.rowcount > 0


def delete_contact(contact_id: str) -> bool:
    with ledger._connect() as con:
        cur = con.execute("DELETE FROM company_contacts WHERE id = ?", (contact_id,))
        return cur.rowcount > 0


def get_business_hours() -> list[dict]:
    """Always returns all 7 weekdays, defaulting any weekday with no row yet
    to 9:00-18:00 open."""
    with ledger._connect() as con:
        rows = {r["weekday"]: dict(r) for r in con.execute("SELECT * FROM business_hours").fetchall()}
    out = []
    for wd in range(7):
        row = rows.get(wd) or {"weekday": wd, "is_closed": 0, "open_time": "09:00", "close_time": "18:00"}
        row = dict(row)
        row["label"] = WEEKDAY_LABELS[wd]
        out.append(row)
    return out


def set_business_hours(hours: list[dict]) -> None:
    with ledger._connect() as con:
        for h in hours:
            con.execute(
                "INSERT INTO business_hours (weekday, is_closed, open_time, close_time) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(weekday) DO UPDATE SET "
                "is_closed=excluded.is_closed, open_time=excluded.open_time, close_time=excluded.close_time",
                (int(h["weekday"]), int(bool(h.get("is_closed"))), h.get("open_time"), h.get("close_time")),
            )


def hours_cover(hours: list[dict], weekday: int, hhmm: str) -> bool:
    """Pure: does `hours` (get_business_hours()'s shape) consider `weekday`
    (0=Mon..6=Sun) at time `hhmm` ("HH:MM") to be open? Zero-padded 24h
    strings compare correctly lexicographically, so no datetime parsing
    needed. Split out from is_open_now() so it's testable without depending
    on the real clock."""
    row = next((h for h in hours if h["weekday"] == weekday), None)
    if row is None or row.get("is_closed"):
        return False
    open_t, close_t = row.get("open_time"), row.get("close_time")
    if not open_t or not close_t:
        return False
    return open_t <= hhmm < close_t


# --- irregular holidays / one-off closures ----------------------------------

def list_holidays() -> list[dict]:
    """Upcoming-first isn't enforced here — the settings UI sorts/filters as
    it likes; this just returns everything stored."""
    with ledger._connect() as con:
        rows = con.execute("SELECT * FROM holiday_overrides ORDER BY date").fetchall()
    return [dict(r) for r in rows]


def add_holiday(date: str, label: str = "", is_closed: bool = True) -> None:
    with ledger._connect() as con:
        con.execute(
            "INSERT INTO holiday_overrides (date, label, is_closed) VALUES (?, ?, ?) "
            "ON CONFLICT(date) DO UPDATE SET label = excluded.label, is_closed = excluded.is_closed",
            (date, label, int(bool(is_closed))),
        )


def delete_holiday(date: str) -> bool:
    with ledger._connect() as con:
        cur = con.execute("DELETE FROM holiday_overrides WHERE date = ?", (date,))
        return cur.rowcount > 0


def resolve_open(hours: list[dict], holidays: list[dict], date: str, weekday: int, hhmm: str) -> bool:
    """Pure: does a specific calendar `date` ("YYYY-MM-DD") override the
    weekly `hours` pattern? A holiday_overrides row wins whenever it exists
    for that exact date — is_closed=True for an unplanned closure (the
    primary use case: a maintenance day), is_closed=False for a one-off
    exception open ALL day (no per-override custom hours — that's out of
    scope here). No matching row -> fall back to the weekly hours_cover()
    check. Kept just as clock-independent/testable as hours_cover()."""
    override = next((h for h in holidays if h["date"] == date), None)
    if override is not None:
        return not override.get("is_closed")
    return hours_cover(hours, weekday, hhmm)


def is_open_now() -> bool:
    now = datetime.now(_JST)
    today = now.strftime("%Y-%m-%d")
    return resolve_open(get_business_hours(), list_holidays(), today, now.weekday(), now.strftime("%H:%M"))
