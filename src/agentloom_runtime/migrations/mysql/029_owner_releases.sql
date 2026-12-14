CREATE TABLE IF NOT EXISTS owner_release_state (
    instance_id VARCHAR(64) NOT NULL PRIMARY KEY,
    source_fingerprint CHAR(64) NOT NULL,
    active_release CHAR(64),
    previous_release CHAR(64),
    generation BIGINT NOT NULL DEFAULT 0,
    last_checked_commit VARCHAR(64)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS owner_releases (
    instance_id VARCHAR(64) NOT NULL,
    release_id CHAR(64) NOT NULL,
    permission_scope CHAR(64) NOT NULL,
    manifest_json JSON NOT NULL,
    rejected_reason VARCHAR(191),
    PRIMARY KEY (instance_id, release_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS owner_release_rows (
    instance_id VARCHAR(64) NOT NULL,
    release_id CHAR(64) NOT NULL,
    layer VARCHAR(16) NOT NULL,
    row_id VARCHAR(255) NOT NULL,
    payload_json JSON NOT NULL,
    embedding_json JSON,
    PRIMARY KEY (instance_id, release_id, layer, row_id),
    FOREIGN KEY (instance_id, release_id) REFERENCES owner_releases (instance_id, release_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS owner_release_revocations (
    instance_id VARCHAR(64) NOT NULL,
    permission_scope CHAR(64) NOT NULL,
    PRIMARY KEY (instance_id, permission_scope)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
