-- Team of instances: partner instances' curated knowledge in the owner's store (agentloom_runtime.kg.team).
--
-- * team_kg_embeddings   one slice per instance. The id is "<instance_id>::<chunk_id>", so the same
--                        pack chunk id from two instances is two rows. The owner's own knowledge stays
--                        in knowledge_embeddings, written only by kg.sync.rebuild.
-- * team_kg_sync_state   per instance: the Git commit the last sync was built from (a client checks it
--                        is an ancestor of its HEAD before syncing, so a stale clone cannot erase newer
--                        knowledge), whether it was forced, and the embedding model.
-- * kg_share             the owner's fast lane for sharing: grants (which expire) and revokes (which win
--                        over any grant). The standing policy is the `share` field on the KG node.
--
-- Old code never reads these tables.

SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS `team_kg_embeddings` (
  `id`              VARCHAR(258) NOT NULL,
  `instance_id`     VARCHAR(64)  NOT NULL,
  `chunk_id`        VARCHAR(191) NOT NULL,
  `source_file`     VARCHAR(191) NOT NULL,
  `node_id`         VARCHAR(191) NULL,
  `node_type`       VARCHAR(64)  NULL,
  `topic`           VARCHAR(512) NULL,
  `content`         LONGTEXT     NOT NULL,
  `embedding`       JSON         NULL,
  `embedding_model` VARCHAR(64)  NOT NULL,
  `content_hash`    CHAR(64)     NOT NULL,
  `created_at`      DATETIME(3)  NULL,
  `updated_at`      DATETIME(3)  NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_tke_instance_chunk` (`instance_id`, `chunk_id`),
  KEY `idx_tke_node` (`node_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS `team_kg_sync_state` (
  `instance_id`     VARCHAR(64)  NOT NULL,
  `last_commit`     VARCHAR(64)  NULL,
  `forced`          TINYINT(1)   NOT NULL DEFAULT 0,
  `embedding_model` VARCHAR(64)  NULL,
  `chunk_count`     INT          NOT NULL DEFAULT 0,
  `synced_by`       VARCHAR(191) NULL,
  `synced_at`       DATETIME(3)  NULL,
  PRIMARY KEY (`instance_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS `kg_share` (
  `id`             BIGINT       NOT NULL AUTO_INCREMENT,
  `owner_instance` VARCHAR(64)  NOT NULL,
  `node_id`        VARCHAR(191) NOT NULL,
  `audience`       VARCHAR(64)  NOT NULL,
  `action`         VARCHAR(8)   NOT NULL,
  `reason`         VARCHAR(512) NULL,
  `created_by`     VARCHAR(191) NULL,
  `created_at`     DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  `expires_at`     DATETIME(3)  NULL,
  PRIMARY KEY (`id`),
  KEY `idx_share_node` (`owner_instance`, `node_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
