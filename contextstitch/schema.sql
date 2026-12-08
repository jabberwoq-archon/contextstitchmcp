-- ContextStitch SQLite schema
-- Mirrors the Fablyos story persistence model:
--   stories     → projects
--   arcs        → topics
--   beats       → sessions
--   facts_ledger → ledger_entries
--
-- All timestamps are Unix epoch integers (INTEGER NOT NULL DEFAULT (unixepoch())).

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- ─────────────────────────────────────────────
-- projects
-- A project is a named codebase.
-- ─────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS projects (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    slug        TEXT    NOT NULL UNIQUE,          -- e.g. "fablyos", "api-v2"
    name        TEXT    NOT NULL,                  -- display name
    repo_path   TEXT,                              -- local checkout path, if known
    created_at  INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at  INTEGER NOT NULL DEFAULT (unixepoch()),
    archived    INTEGER NOT NULL DEFAULT 0         -- 0=active, 1=archived
);

-- ─────────────────────────────────────────────
-- topics
-- A topic is a persistent subcontext within a project.
-- e.g. "auth", "data-layer", "rate-limiting"
-- ─────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS topics (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id  INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    slug        TEXT    NOT NULL,                  -- unique within project
    name        TEXT    NOT NULL,
    description TEXT,
    created_at  INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at  INTEGER NOT NULL DEFAULT (unixepoch()),
    archived    INTEGER NOT NULL DEFAULT 0,
    UNIQUE(project_id, slug)
);

-- ─────────────────────────────────────────────
-- sessions
-- A session is one context window of work.
-- Analogous to a Fablyos "beat" but at the session level.
-- ─────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sessions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id  INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    topic_id    INTEGER REFERENCES topics(id) ON DELETE SET NULL,
    seq         INTEGER NOT NULL,                  -- session number within project, 1-based
    model       TEXT,                              -- e.g. "claude-sonnet-4-6", "codestral-latest"
    started_at  INTEGER NOT NULL DEFAULT (unixepoch()),
    ended_at    INTEGER,
    handoff_doc TEXT,                              -- generated handoff markdown
    summary     TEXT,                              -- one-line human summary
    UNIQUE(project_id, seq)
);

-- ─────────────────────────────────────────────
-- ledger_entries
-- The state ledger. One row per claim.
-- Entry types mirror Fablyos fact categories adapted for code.
-- ─────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS ledger_entries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id      INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    topic_id        INTEGER REFERENCES topics(id) ON DELETE SET NULL,
    -- type: interface | invariant | convention | open_decision |
    --        resolved_decision | file_responsibility | deprecated
    entry_type      TEXT    NOT NULL,
    subject         TEXT    NOT NULL,              -- e.g. "UserAuth", "all_writes", "naming"
    predicate       TEXT    NOT NULL,              -- e.g. "contract", "rule", "convention_value"
    value           TEXT    NOT NULL,              -- the actual claim text
    pinned          INTEGER NOT NULL DEFAULT 0,    -- 1 = always include in prefix
    settled         INTEGER NOT NULL DEFAULT 0,    -- 1 = do-not-re-derive flag
    superseded_by   INTEGER REFERENCES ledger_entries(id),
    source_session  INTEGER REFERENCES sessions(id),
    created_at      INTEGER NOT NULL DEFAULT (unixepoch()),
    -- slip-learning weight (0.6–1.8, prior 1.0)
    catch_count     INTEGER NOT NULL DEFAULT 0,
    observation_count INTEGER NOT NULL DEFAULT 0,
    selection_weight REAL   NOT NULL DEFAULT 1.0,
    evidence_file   TEXT,                          -- file the claim cited (re-checked at session start)
    evidence_quote  TEXT,                          -- exact text cited from that file
    check_kind      TEXT,                          -- forbid | require (NULL = no check)
    check_pattern   TEXT,                          -- Python regex, at most 200 characters
    check_glob      TEXT,                          -- files the check reads, e.g. "*.py"
    check_exclude   TEXT                           -- one glob the check skips
);

-- Route paths present in the repository at the end of each session (missing-route alarm).
CREATE TABLE IF NOT EXISTS route_snapshots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id  INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    session_id  INTEGER REFERENCES sessions(id) ON DELETE SET NULL,
    paths       TEXT    NOT NULL,                  -- JSON list of route paths
    created_at  INTEGER NOT NULL DEFAULT (unixepoch())
);

-- Routes the developer removed on purpose (`cs forget-route`). Snapshots up to
-- after_snapshot_id no longer count for that path; if the route comes back in a later
-- snapshot and disappears again, it is reported again.
CREATE TABLE IF NOT EXISTS route_removals (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id         INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    path               TEXT    NOT NULL,
    after_snapshot_id  INTEGER NOT NULL DEFAULT 0,
    created_at         INTEGER NOT NULL DEFAULT (unixepoch())
);

-- ─────────────────────────────────────────────
-- verification_log
-- Every claim check is recorded here.
-- Principle 8: trace everything.
-- ─────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS verification_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id      INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    entry_id        INTEGER REFERENCES ledger_entries(id) ON DELETE SET NULL,
    check_type      TEXT    NOT NULL,              -- "string_match" | "artifact_exists" | "model_judge"
    claim_text      TEXT    NOT NULL,
    evidence        TEXT,                          -- artifact path, test name, etc.
    result          TEXT    NOT NULL,              -- "pass" | "fail" | "deferred"
    reason          TEXT,
    checked_at      INTEGER NOT NULL DEFAULT (unixepoch())
);

-- ─────────────────────────────────────────────
-- open_decisions
-- Explicitly open questions, selectable for LLM reasoning.
-- ─────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS open_decisions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id  INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    topic_id    INTEGER REFERENCES topics(id) ON DELETE SET NULL,
    question    TEXT    NOT NULL,
    context     TEXT,                              -- background, constraints
    raised_session INTEGER REFERENCES sessions(id),
    resolved_at INTEGER,
    resolution  TEXT,
    promoted_entry_id INTEGER REFERENCES ledger_entries(id),
    created_at  INTEGER NOT NULL DEFAULT (unixepoch())
);

-- Changes a later session wants to make to a settled entry that protects the decision
-- (invariant, convention, resolved_decision). Held here until `cs accept` or `cs reject`.
-- status: pending | accepted | rejected | withdrawn
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    entry_id INTEGER NOT NULL REFERENCES ledger_entries(id) ON DELETE CASCADE,
    entry_type TEXT NOT NULL, subject TEXT NOT NULL, predicate TEXT NOT NULL, value TEXT NOT NULL,
    evidence_file TEXT, evidence_quote TEXT,
    source_session INTEGER REFERENCES sessions(id),
    status TEXT NOT NULL DEFAULT 'pending',
    created_at INTEGER NOT NULL DEFAULT (unixepoch())
);

-- Small key/value store for harness state (for example the ledger file version).
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- ─────────────────────────────────────────────
-- token_usage
-- Per-session token accounting.
-- Mirrors Fablyos usage/usage_daily tables.
-- ─────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS token_usage (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id      INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    project_id      INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    model           TEXT    NOT NULL,                  -- model that produced the tokens
    input_tokens    INTEGER NOT NULL DEFAULT 0,
    output_tokens   INTEGER NOT NULL DEFAULT 0,
    -- cost stored as micro-USD (integer) to avoid float rounding;
    -- e.g. $0.001234 → 1234  (divide by 1_000_000 to get USD)
    cost_usd        REAL    NOT NULL DEFAULT 0.0,      -- computed at record time
    recorded_at     INTEGER NOT NULL DEFAULT (unixepoch())
);

-- ─────────────────────────────────────────────
-- project_budget
-- Per-project token budget thresholds.
-- Mirrors Fablyos monthly_allowance / warn_usd / crit_usd / warn_days model.
-- Stored separately so schema migration doesn't ALTER projects.
-- ─────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS project_budget (
    project_id          INTEGER PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
    monthly_budget_usd  REAL    NOT NULL DEFAULT 0.0,  -- 0 = unlimited
    warn_usd            REAL    NOT NULL DEFAULT 0.0,  -- alert threshold (dollars spent)
    crit_usd            REAL    NOT NULL DEFAULT 0.0,  -- critical threshold
    warn_days           INTEGER NOT NULL DEFAULT 0,    -- alert N days before month end when low
    updated_at          INTEGER NOT NULL DEFAULT (unixepoch())
);

-- ─────────────────────────────────────────────
-- Views — budget helpers
-- ─────────────────────────────────────────────

-- Current-month spend per project (UTC month boundary).
CREATE VIEW IF NOT EXISTS v_spend_month AS
SELECT
    tu.project_id,
    SUM(tu.input_tokens)  AS input_tokens,
    SUM(tu.output_tokens) AS output_tokens,
    SUM(tu.cost_usd)      AS cost_usd,
    COUNT(DISTINCT tu.session_id) AS sessions
FROM token_usage tu
WHERE strftime('%Y-%m', tu.recorded_at, 'unixepoch') =
      strftime('%Y-%m', 'now')
GROUP BY tu.project_id;

-- Today's spend per project (UTC day boundary).
CREATE VIEW IF NOT EXISTS v_spend_today AS
SELECT
    tu.project_id,
    SUM(tu.input_tokens)  AS input_tokens,
    SUM(tu.output_tokens) AS output_tokens,
    SUM(tu.cost_usd)      AS cost_usd,
    COUNT(DISTINCT tu.session_id) AS sessions
FROM token_usage tu
WHERE date(tu.recorded_at, 'unixepoch') = date('now')
GROUP BY tu.project_id;

-- All-time spend per project.
CREATE VIEW IF NOT EXISTS v_spend_total AS
SELECT
    tu.project_id,
    SUM(tu.input_tokens)  AS input_tokens,
    SUM(tu.output_tokens) AS output_tokens,
    SUM(tu.cost_usd)      AS cost_usd,
    COUNT(DISTINCT tu.session_id) AS sessions
FROM token_usage tu
GROUP BY tu.project_id;

-- Combined budget status per project.
CREATE VIEW IF NOT EXISTS v_budget_status AS
SELECT
    p.id            AS project_id,
    p.slug          AS project_slug,
    p.name          AS project_name,
    COALESCE(pb.monthly_budget_usd, 0.0) AS monthly_budget_usd,
    COALESCE(pb.warn_usd,  0.0) AS warn_usd,
    COALESCE(pb.crit_usd,  0.0) AS crit_usd,
    COALESCE(pb.warn_days, 0)   AS warn_days,
    COALESCE(sm.cost_usd,  0.0) AS spend_month,
    COALESCE(st.cost_usd,  0.0) AS spend_today,
    COALESCE(sa.cost_usd,  0.0) AS spend_total,
    COALESCE(sm.input_tokens,  0) AS month_input_tokens,
    COALESCE(sm.output_tokens, 0) AS month_output_tokens,
    COALESCE(sm.sessions,      0) AS month_sessions,
    -- level: 0=ok, 1=warn, 2=crit
    CASE
        WHEN pb.crit_usd > 0 AND COALESCE(sm.cost_usd, 0) >= pb.crit_usd THEN 2
        WHEN pb.warn_usd > 0 AND COALESCE(sm.cost_usd, 0) >= pb.warn_usd THEN 1
        ELSE 0
    END AS budget_level
FROM projects p
LEFT JOIN project_budget pb  ON pb.project_id = p.id
LEFT JOIN v_spend_month  sm  ON sm.project_id = p.id
LEFT JOIN v_spend_today  st  ON st.project_id = p.id
LEFT JOIN v_spend_total  sa  ON sa.project_id = p.id
WHERE p.archived = 0;

-- ─────────────────────────────────────────────
-- Indexes
-- ─────────────────────────────────────────────
CREATE INDEX IF NOT EXISTS idx_ledger_project     ON ledger_entries(project_id);
CREATE INDEX IF NOT EXISTS idx_ledger_topic       ON ledger_entries(topic_id);
CREATE INDEX IF NOT EXISTS idx_ledger_superseded  ON ledger_entries(superseded_by);
CREATE INDEX IF NOT EXISTS idx_ledger_active      ON ledger_entries(project_id, superseded_by)
    WHERE superseded_by IS NULL;
CREATE INDEX IF NOT EXISTS idx_sessions_project   ON sessions(project_id, seq);
CREATE INDEX IF NOT EXISTS idx_usage_session      ON token_usage(session_id);
CREATE INDEX IF NOT EXISTS idx_usage_project      ON token_usage(project_id);
CREATE INDEX IF NOT EXISTS idx_usage_recorded     ON token_usage(project_id, recorded_at);
CREATE INDEX IF NOT EXISTS idx_vlog_session       ON verification_log(session_id);
CREATE INDEX IF NOT EXISTS idx_open_project       ON open_decisions(project_id, resolved_at);

-- ─────────────────────────────────────────────
-- session_events
-- Benchmark instrumentation: L1 tool_call, L2 msg_classify, L3 summary_audit.
-- Written by harness/benchmark/instrument.py and benchmark/runner.py.
-- arm = 'treatment' (ContextStitch) or 'control' (vanilla Mistral).
-- ─────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS session_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    project_id  INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    -- Which benchmark arm produced this event.
    arm         TEXT    NOT NULL CHECK(arm IN ('treatment', 'control', 'off', 'compact', 'cs')),
    -- Instrumentation layer that emitted the event.
    event_type  TEXT    NOT NULL CHECK(event_type IN ('tool_call', 'msg_classify', 'summary_audit')),
    -- JSON payload — schema varies by event_type (see instrument.py).
    payload     TEXT    NOT NULL DEFAULT '{}',
    recorded_at INTEGER NOT NULL DEFAULT (unixepoch())
);

CREATE INDEX IF NOT EXISTS idx_events_session     ON session_events(session_id);
CREATE INDEX IF NOT EXISTS idx_events_arm         ON session_events(arm, event_type);

-- ─────────────────────────────────────────────
-- Views
-- ─────────────────────────────────────────────

-- Active ledger for a project (not superseded).
-- Usage: SELECT * FROM v_active_ledger WHERE project_id = ?
CREATE VIEW IF NOT EXISTS v_active_ledger AS
SELECT
    le.*,
    p.slug  AS project_slug,
    t.slug  AS topic_slug,
    s.seq   AS source_seq
FROM ledger_entries le
JOIN projects p ON p.id = le.project_id
LEFT JOIN topics  t ON t.id = le.topic_id
LEFT JOIN sessions s ON s.id = le.source_session
WHERE le.superseded_by IS NULL;

-- Active open decisions (unresolved).
CREATE VIEW IF NOT EXISTS v_open_decisions AS
SELECT
    od.*,
    p.slug  AS project_slug,
    t.slug  AS topic_slug
FROM open_decisions od
JOIN projects p ON p.id = od.project_id
LEFT JOIN topics  t ON t.id = od.topic_id
WHERE od.resolved_at IS NULL;
