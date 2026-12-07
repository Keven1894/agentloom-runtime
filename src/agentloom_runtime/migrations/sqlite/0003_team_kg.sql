-- Team of instances on the local SQLite store: the same three tables as MySQL 025_team_kg.sql
-- (see that file for what each holds).

CREATE TABLE IF NOT EXISTS team_kg_embeddings (
  id              TEXT NOT NULL PRIMARY KEY,
  instance_id     TEXT NOT NULL,
  chunk_id        TEXT NOT NULL,
  source_file     TEXT NOT NULL,
  node_id         TEXT,
  node_type       TEXT,
  topic           TEXT,
  content         TEXT NOT NULL,
  embedding       TEXT,
  embedding_model TEXT NOT NULL,
  content_hash    TEXT NOT NULL,
  created_at      TEXT,
  updated_at      TEXT,
  UNIQUE (instance_id, chunk_id)
);

CREATE INDEX IF NOT EXISTS idx_tke_node ON team_kg_embeddings (node_id);

CREATE TABLE IF NOT EXISTS team_kg_sync_state (
  instance_id     TEXT NOT NULL PRIMARY KEY,
  last_commit     TEXT,
  forced          INTEGER NOT NULL DEFAULT 0,
  embedding_model TEXT,
  chunk_count     INTEGER NOT NULL DEFAULT 0,
  synced_by       TEXT,
  synced_at       TEXT
);

CREATE TABLE IF NOT EXISTS kg_share (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_instance TEXT NOT NULL,
  node_id        TEXT NOT NULL,
  audience       TEXT NOT NULL,
  action         TEXT NOT NULL,
  reason         TEXT,
  created_by     TEXT,
  created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now', 'localtime')),
  expires_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_share_node ON kg_share (owner_instance, node_id);
