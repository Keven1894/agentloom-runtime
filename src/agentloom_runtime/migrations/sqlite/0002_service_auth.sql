-- Service shell: caller tokens and a decision audit (agentloom_runtime.service).
-- The SQLite form of mysql/024_service_auth.sql; see that file for the columns.

CREATE TABLE IF NOT EXISTS service_tokens (
  token_id TEXT NOT NULL PRIMARY KEY,
  agent TEXT NOT NULL,
  caller_class TEXT NOT NULL,
  scopes TEXT NOT NULL DEFAULT '',
  audience TEXT NOT NULL,
  secret_sha256 TEXT NOT NULL UNIQUE,
  created_at AL_DATETIME_TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
  expires_at AL_DATETIME_TEXT,
  revoked_at AL_DATETIME_TEXT,
  last_used_at AL_DATETIME_TEXT,
  note TEXT
);

CREATE INDEX IF NOT EXISTS idx_service_tokens_agent ON service_tokens (agent);

CREATE TABLE IF NOT EXISTS service_audit (
  audit_id TEXT NOT NULL PRIMARY KEY,
  occurred_at AL_DATETIME_TEXT NOT NULL,
  audience TEXT,
  token_id TEXT,
  agent TEXT,
  caller_class TEXT NOT NULL,
  tool TEXT NOT NULL,
  effect TEXT,
  decision TEXT NOT NULL,
  reason TEXT,
  mode TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_service_audit_time ON service_audit (occurred_at);
CREATE INDEX IF NOT EXISTS idx_service_audit_decision ON service_audit (decision, occurred_at);
