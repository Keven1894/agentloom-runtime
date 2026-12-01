-- Working-session memory (Layer 0) for the local SQLite store.
--
-- The SQLite store is a single-user starting point: sessions, checkpoints, lanes,
-- the host activity used by the fork guard, workspace aliases. It is the current
-- shape of the MySQL session tables (migrations 004-023), flattened into one file,
-- because SQLite cannot replay the MySQL history (ALTER ... MODIFY / ADD CONSTRAINT /
-- generated SHA2 keys). The transcript archive, batch-job traces and session-service
-- tokens are MySQL-only and are not created here.
--
-- Differences from MySQL, each deliberate:
--   * Timestamps are AL_DATETIME_TEXT: local time as 'YYYY-MM-DD HH:MM:SS.fff' text,
--     the same convention as MySQL DATETIME(3); the adapter returns datetime objects.
--   * updated_at has no ON UPDATE: the runtime writes it explicitly wherever it
--     should move (and the MySQL schema keeps its ON UPDATE as a safety net).
--   * "One open session per identity and lane" is a partial unique index rather than
--     MySQL's generated SHA2 key; same rule.
--   * Identity columns compare case-insensitively (COLLATE NOCASE), as MySQL's
--     _ai_ci collation does for these ASCII ids and URLs.

CREATE TABLE IF NOT EXISTS agent_sessions (
  session_id          TEXT NOT NULL PRIMARY KEY,
  agent_id            TEXT NOT NULL COLLATE NOCASE,
  operator_id         TEXT NOT NULL COLLATE NOCASE,
  workspace_key       TEXT NOT NULL COLLATE NOCASE,
  lane                TEXT NOT NULL DEFAULT 'default' COLLATE NOCASE,
  parent_session_id   TEXT REFERENCES agent_sessions (session_id) ON DELETE SET NULL,
  fork_checkpoint_id  TEXT REFERENCES session_checkpoints (checkpoint_id) ON DELETE SET NULL,
  fork_reason         TEXT,
  status              TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'parked', 'closed')),
  title               TEXT,
  workspace_path_hint TEXT,
  host_hint           TEXT,
  ide_hint            TEXT,
  created_at          AL_DATETIME_TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
  updated_at          AL_DATETIME_TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
  last_checkpoint_at  AL_DATETIME_TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_sessions_open
  ON agent_sessions (agent_id, operator_id, workspace_key, lane) WHERE status = 'open';
CREATE INDEX IF NOT EXISTS idx_agent_sessions_lane
  ON agent_sessions (agent_id, operator_id, workspace_key, lane, status);
CREATE INDEX IF NOT EXISTS idx_agent_sessions_workspace ON agent_sessions (workspace_key);
CREATE INDEX IF NOT EXISTS idx_agent_sessions_updated ON agent_sessions (updated_at);
CREATE INDEX IF NOT EXISTS idx_agent_sessions_parent ON agent_sessions (parent_session_id);

CREATE TABLE IF NOT EXISTS session_checkpoints (
  checkpoint_id             TEXT NOT NULL PRIMARY KEY,
  session_id                TEXT NOT NULL REFERENCES agent_sessions (session_id) ON DELETE CASCADE,
  schema_version            INTEGER NOT NULL DEFAULT 1,
  created_at                AL_DATETIME_TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
  host_hint                 TEXT,
  ide_hint                  TEXT,
  vcs_head                  TEXT,
  vcs_branch                TEXT,
  vcs_status_summary        TEXT,
  open_plan_path            TEXT,
  next_action               TEXT,
  decisions_json            TEXT,
  transcript_citations_json TEXT,
  payload_json              TEXT
);

CREATE INDEX IF NOT EXISTS idx_session_checkpoints_session
  ON session_checkpoints (session_id, created_at);

CREATE TABLE IF NOT EXISTS session_hosts (
  session_id    TEXT NOT NULL REFERENCES agent_sessions (session_id) ON DELETE CASCADE,
  host          TEXT NOT NULL COLLATE NOCASE,
  ide           TEXT,
  first_seen_at AL_DATETIME_TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
  last_seen_at  AL_DATETIME_TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
  PRIMARY KEY (session_id, host)
);

CREATE INDEX IF NOT EXISTS idx_session_hosts_seen ON session_hosts (session_id, last_seen_at);

CREATE TABLE IF NOT EXISTS workspace_aliases (
  alias_key     TEXT NOT NULL PRIMARY KEY COLLATE NOCASE,
  canonical_key TEXT NOT NULL COLLATE NOCASE,
  note          TEXT,
  created_at    AL_DATETIME_TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_workspace_aliases_canonical ON workspace_aliases (canonical_key);
