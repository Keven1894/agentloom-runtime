-- Who may read which item, on the local SQLite store: the same tables as MySQL 030_sharing_spaces.sql
-- (see that file for what each holds).

CREATE TABLE IF NOT EXISTS sharing_space (
  space_id       TEXT NOT NULL PRIMARY KEY,
  owner_instance TEXT NOT NULL,
  name           TEXT NOT NULL,
  created_at     TEXT NOT NULL,
  archived_at    TEXT
);

CREATE TABLE IF NOT EXISTS sharing_member (
  space_id        TEXT NOT NULL,
  member_instance TEXT NOT NULL,
  added_by        TEXT,
  added_at        TEXT NOT NULL,
  PRIMARY KEY (space_id, member_instance)
);

CREATE TABLE IF NOT EXISTS sharing_label (
  owner_instance TEXT NOT NULL,
  item_kind      TEXT NOT NULL,
  item_id        TEXT NOT NULL,
  audience_kind  TEXT NOT NULL,
  audience_id    TEXT NOT NULL,
  note           TEXT,
  set_by         TEXT,
  set_at         TEXT NOT NULL,
  expires_at     TEXT,
  PRIMARY KEY (owner_instance, item_kind, item_id, audience_kind, audience_id)
);

CREATE TABLE IF NOT EXISTS sharing_audit (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  at      TEXT NOT NULL,
  actor   TEXT NOT NULL,
  action  TEXT NOT NULL,
  target  TEXT NOT NULL,
  outcome TEXT NOT NULL,
  detail  TEXT
);

CREATE INDEX IF NOT EXISTS idx_sharing_audit_actor ON sharing_audit (actor, id);
