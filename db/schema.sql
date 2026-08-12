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
    created_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_llm_call ON llm_calls(call_id);
CREATE INDEX IF NOT EXISTS idx_llm_stage ON llm_calls(stage);
