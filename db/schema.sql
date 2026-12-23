PRAGMA journal_mode = WAL;

-- One row per phone call / browser session
CREATE TABLE IF NOT EXISTS calls (
    id              TEXT PRIMARY KEY,        -- uuid4
    started_at      TEXT NOT NULL,           -- ISO8601 UTC
    ended_at        TEXT,
    channel         TEXT NOT NULL,           -- 'browser' | 'twilio'
    outcome         TEXT,                    -- 'resolved' | 'escalated' | 'abandoned'
    intent          TEXT,                    -- unused legacy column, superseded by `category`
    category        TEXT,                    -- 苦情|予約変更|新規予約・見積もり|キャンセル|問い合わせ|その他
    turn_count      INTEGER DEFAULT 0,
    total_cost_usd  REAL DEFAULT 0.0,
    duration_ms     INTEGER,
    review_status   TEXT NOT NULL DEFAULT 'new'  -- 'new' | 'processing' | 'archived' (operator board)
);

-- One row per caller utterance + agent response
CREATE TABLE IF NOT EXISTS turns (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id           TEXT NOT NULL REFERENCES calls(id),
    turn_index        INTEGER NOT NULL,
    caller_text       TEXT,                  -- PII-MASKED (see 05_SECURITY)
    agent_text        TEXT,
    intent            TEXT,
    confidence        REAL,
    escalated         INTEGER DEFAULT 0,
    created_at        TEXT NOT NULL
);

-- One row per LLM call. THIS IS THE SCORING TABLE.
CREATE TABLE IF NOT EXISTS llm_calls (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id            TEXT,
    turn_index         INTEGER,
    stage              TEXT NOT NULL,        -- guard|asr_intent|retrieve|reply|tts|briefing
    requested_model    TEXT NOT NULL,        -- what we asked for
    served_model       TEXT,                 -- what OrcaRouter actually used
    prompt_tokens      INTEGER DEFAULT 0,
    completion_tokens  INTEGER DEFAULT 0,
    reasoning_tokens   INTEGER DEFAULT 0,    -- subset of completion_tokens
    cached_tokens      INTEGER DEFAULT 0,
    cost_usd           REAL DEFAULT 0.0,
    latency_ms         INTEGER,
    status             INTEGER,              -- HTTP status
    attempt            INTEGER DEFAULT 1,    -- 2 = failover retry
    error              TEXT,
    rescued            INTEGER NOT NULL DEFAULT 0, -- 1 = failed, but the fallback attempt succeeded
    created_at         TEXT NOT NULL
);

-- Synced from GET /v1/models at startup
CREATE TABLE IF NOT EXISTS pricing (
    model                   TEXT PRIMARY KEY,
    prompt_per_million      REAL,
    completion_per_million  REAL,
    context_length          INTEGER,
    modalities              TEXT,             -- JSON array as text
    fetched_at              TEXT NOT NULL
);

-- Structured handoff for the human operator
CREATE TABLE IF NOT EXISTS briefings (
    call_id        TEXT PRIMARY KEY REFERENCES calls(id),
    summary        TEXT,                      -- 2-3 lines, Japanese
    caller_name    TEXT,                      -- masked
    callback_phone TEXT,                      -- masked
    urgency        TEXT,                      -- high|normal|low|none (none = no caller data)
    notes          TEXT,                      -- caveats/contradictions/ambiguities, not a scripted reply
    flagged        INTEGER NOT NULL DEFAULT 0, -- guard.screen() BLOCK on the full transcript (briefing.py)
    ai_failed      INTEGER NOT NULL DEFAULT 0, -- briefing LLM failed; degraded card built without AI (briefing.py)
    created_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_llm_call ON llm_calls(call_id);
CREATE INDEX IF NOT EXISTS idx_llm_stage ON llm_calls(stage);

-- Company/AI configuration, editable via the settings page. Read fresh on
-- every use (app/settings.py) rather than cached, since it changes rarely
-- and a DB read is cheap.
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Per-weekday operating hours, Python's date.weekday() convention (0=Mon .. 6=Sun).
-- Replaces the old flat 9-18 constant in app/pipeline.py.
CREATE TABLE IF NOT EXISTS business_hours (
    weekday    INTEGER PRIMARY KEY,
    is_closed  INTEGER NOT NULL DEFAULT 0,
    open_time  TEXT,                      -- "09:00"
    close_time TEXT                       -- "18:00"
);

-- FAQ knowledge base, editable via settings. Source of truth once migrated
-- from data/faq_ja.yaml (app/faq.py migrates it in automatically the first
-- time this table is empty) — the YAML is a one-time seed only after that,
-- not a second source of truth.
CREATE TABLE IF NOT EXISTS faq_entries (
    id   TEXT PRIMARY KEY,
    q    TEXT NOT NULL,
    a    TEXT NOT NULL,
    tags TEXT                             -- JSON array as text, optional
);

-- Labeled phone numbers / addresses (e.g. "問い合わせ用" vs "契約者様サポート"
-- for phone, "本社" vs "福岡支店" for address) — lets the AI pick the
-- contextually right one instead of always reciting a single flat value.
-- Migrated in from the old flat settings.company_phone/company_address keys
-- the first time this table is empty (app/settings.py).
CREATE TABLE IF NOT EXISTS company_contacts (
    id         TEXT PRIMARY KEY,
    type       TEXT NOT NULL,              -- 'phone' | 'address'
    label      TEXT NOT NULL,
    value      TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0
);

-- One-off date overrides on top of the weekly business_hours pattern (e.g. an
-- unplanned maintenance day). A specific date here beats the weekday default
-- when both apply — see app/settings.py's resolve_open().
CREATE TABLE IF NOT EXISTS holiday_overrides (
    date      TEXT PRIMARY KEY,            -- "2026-08-15"
    label     TEXT,
    is_closed INTEGER NOT NULL DEFAULT 1
);

-- Fixed, pre-recorded announcements played automatically at the edges of a
-- call — before the AI starts listening, and at call end/handoff. The
-- ongoing conversation in between stays fully dynamic/LLM-driven; this is
-- deliberately NOT a scripting system for the conversation itself, just for
-- mandatory/branding announcements a company wants said verbatim (e.g. "this
-- call may be recorded"). Every call plays the full queue for its slot, in
-- sort_order, every time — no per-phrase conditions in this pass.
CREATE TABLE IF NOT EXISTS announcement_phrases (
    id                 TEXT PRIMARY KEY,
    slot               TEXT NOT NULL,       -- 'pre_listen' | 'closing'
    text               TEXT NOT NULL,
    sort_order         INTEGER NOT NULL DEFAULT 0,
    audio_generated_at TEXT                 -- NULL = never generated, or stale (text edited since)
);

-- Staff logins gating /operator, /settings, call history, and the simulator
-- (app/auth.py). Deliberately no roles/permissions — every account has
-- identical access, this just distinguishes who's logged in.
CREATE TABLE IF NOT EXISTS accounts (
    id            TEXT PRIMARY KEY,   -- uuid4
    username      TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,      -- PBKDF2-HMAC-SHA256, see app/auth.py
    salt          TEXT NOT NULL,      -- per-account, hex
    created_at    TEXT NOT NULL
);
