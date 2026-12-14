CREATE TABLE IF NOT EXISTS business_versions (
  source_kind TEXT NOT NULL, source_id TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (source_kind, source_id)
);
CREATE TABLE IF NOT EXISTS business_mutations (
  actor TEXT NOT NULL, event_id TEXT NOT NULL, operation TEXT NOT NULL, body_sha256 TEXT NOT NULL,
  result_json TEXT, created_at AL_DATETIME_TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
  PRIMARY KEY (actor, event_id)
);
CREATE TABLE IF NOT EXISTS business_search_documents (
  source_kind TEXT NOT NULL, source_id TEXT NOT NULL, source_version TEXT NOT NULL,
  title TEXT NOT NULL, content TEXT NOT NULL, reporter TEXT, recipient TEXT,
  updated_at AL_DATETIME_TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
  PRIMARY KEY (source_kind, source_id)
);
