-- Shared transactional outbox. Contains references and hashes, never source bodies.
CREATE TABLE IF NOT EXISTS memory_index_events (
  source_kind VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  source_id VARCHAR(191) COLLATE utf8mb4_bin NOT NULL,
  revision BIGINT NOT NULL DEFAULT 1,
  source_version CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  indexed_version CHAR(64) CHARACTER SET ascii COLLATE ascii_bin,
  state VARCHAR(16) NOT NULL DEFAULT 'pending',
  attempts BIGINT NOT NULL DEFAULT 0,
  available_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  lease_token CHAR(36) CHARACTER SET ascii COLLATE ascii_bin,
  lease_until DATETIME(3),
  error_code VARCHAR(100),
  updated_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (source_kind, source_id),
  INDEX idx_memory_index_ready (state, available_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
