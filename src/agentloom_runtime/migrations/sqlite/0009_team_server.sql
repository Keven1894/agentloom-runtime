-- The team server on SQLite, for tests and trials: MySQL 031_team_server.sql, and the two message tables
-- that MySQL has in its core schema (001).

CREATE TABLE IF NOT EXISTS messages (
  id          TEXT NOT NULL PRIMARY KEY,
  reporter    TEXT NOT NULL,
  recipient   TEXT,
  title       TEXT NOT NULL,
  description TEXT NOT NULL,
  category    TEXT NOT NULL,
  severity    TEXT NOT NULL DEFAULT 'medium',
  status      TEXT NOT NULL DEFAULT 'open',
  context     TEXT,
  resolution  TEXT,
  resolved_by TEXT,
  resolved_at AL_DATETIME_TEXT,
  project_id  TEXT,
  created_at  AL_DATETIME_TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
  updated_at  AL_DATETIME_TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS message_replies (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  message_id TEXT NOT NULL,
  author     TEXT NOT NULL,
  note       TEXT NOT NULL,
  draft      INTEGER DEFAULT 0,
  created_at AL_DATETIME_TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_message_replies_message ON message_replies (message_id);

CREATE TABLE IF NOT EXISTS message_reads (
  agent_id      TEXT NOT NULL,
  message_id    TEXT NOT NULL,
  last_reply_id INTEGER NOT NULL DEFAULT 0,
  seen_at       INTEGER NOT NULL,
  PRIMARY KEY (agent_id, message_id)
);

CREATE TABLE IF NOT EXISTS team_codes (
  code_id     TEXT NOT NULL PRIMARY KEY,
  kind        TEXT NOT NULL,
  member      TEXT NOT NULL,
  subject     TEXT NOT NULL,
  code_sha256 TEXT NOT NULL,
  network     TEXT NOT NULL,
  mailed      INTEGER NOT NULL DEFAULT 0,
  attempts    INTEGER NOT NULL DEFAULT 0,
  created_at  INTEGER NOT NULL,
  expires_at  INTEGER NOT NULL,
  used_at     INTEGER
);

CREATE INDEX IF NOT EXISTS idx_team_codes_time ON team_codes (created_at);

CREATE TABLE IF NOT EXISTS team_web_sessions (
  session_sha256 TEXT NOT NULL PRIMARY KEY,
  member         TEXT NOT NULL,
  created_at     INTEGER NOT NULL,
  last_seen_at   INTEGER NOT NULL,
  idle_seconds   INTEGER NOT NULL,
  expires_at     INTEGER NOT NULL,
  revoked_at     INTEGER,
  network        TEXT NOT NULL,
  browser        TEXT
);

CREATE INDEX IF NOT EXISTS idx_team_web_member ON team_web_sessions (member);
