CREATE TABLE IF NOT EXISTS owner_release_state (
    instance_id TEXT NOT NULL PRIMARY KEY,
    source_fingerprint TEXT NOT NULL,
    active_release TEXT,
    previous_release TEXT,
    generation INTEGER NOT NULL DEFAULT 0,
    last_checked_commit TEXT
);

CREATE TABLE IF NOT EXISTS owner_releases (
    instance_id TEXT NOT NULL,
    release_id TEXT NOT NULL,
    permission_scope TEXT NOT NULL,
    manifest_json TEXT NOT NULL,
    rejected_reason TEXT,
    PRIMARY KEY (instance_id, release_id)
);

CREATE TABLE IF NOT EXISTS owner_release_rows (
    instance_id TEXT NOT NULL,
    release_id TEXT NOT NULL,
    layer TEXT NOT NULL,
    row_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    embedding_json TEXT,
    PRIMARY KEY (instance_id, release_id, layer, row_id),
    FOREIGN KEY (instance_id, release_id) REFERENCES owner_releases (instance_id, release_id)
);

CREATE TABLE IF NOT EXISTS owner_release_revocations (
    instance_id TEXT NOT NULL,
    permission_scope TEXT NOT NULL,
    PRIMARY KEY (instance_id, permission_scope)
);
