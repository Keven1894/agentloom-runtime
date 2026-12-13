CREATE TABLE IF NOT EXISTS memory_index_events (
  source_kind TEXT NOT NULL,
  source_id TEXT NOT NULL,
  revision INTEGER NOT NULL DEFAULT 1,
  source_version TEXT NOT NULL,
  indexed_version TEXT,
  state TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  available_at AL_DATETIME_TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
  lease_token TEXT,
  lease_until AL_DATETIME_TEXT,
  error_code TEXT,
  updated_at AL_DATETIME_TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
  PRIMARY KEY (source_kind, source_id)
);
CREATE INDEX IF NOT EXISTS idx_memory_index_ready ON memory_index_events (state, available_at);
