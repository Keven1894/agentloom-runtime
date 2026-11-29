-- Session service: personal tokens and an audit trail.
--
-- Remote clients reach session memory through a service instead of holding
-- database credentials. A client presents a personal token; the service looks
-- the token up here, derives the agent it belongs to, and only then touches
-- agent_sessions. Only sha256(secret) is stored; the plaintext is shown once
-- when the token is issued.
--
-- Old code never reads these tables, and a deployment that does not run the
-- service can leave them empty.

SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS `session_service_tokens` (
  `token_id` VARCHAR(32) NOT NULL,
  `agent_id` VARCHAR(191) NOT NULL,
  `secret_sha256` CHAR(64) NOT NULL,
  `scopes` VARCHAR(191) NOT NULL DEFAULT 'agent',
  `created_at` DATETIME NULL DEFAULT CURRENT_TIMESTAMP,
  `expires_at` DATETIME NULL,
  `revoked_at` DATETIME NULL,
  `last_used_at` DATETIME NULL,
  `note` VARCHAR(512) NULL,
  PRIMARY KEY (`token_id`),
  KEY `idx_session_service_tokens_agent` (`agent_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS `session_service_audit` (
  `audit_id` CHAR(32) NOT NULL,
  `occurred_at` DATETIME NOT NULL,
  `token_id` VARCHAR(32) NULL,
  `agent_id` VARCHAR(191) NULL,
  `op` VARCHAR(64) NOT NULL,
  `status` SMALLINT NOT NULL,
  `session_id` VARCHAR(64) NULL,
  `detail` VARCHAR(512) NULL,
  PRIMARY KEY (`audit_id`),
  KEY `idx_session_service_audit_agent_time` (`agent_id`, `occurred_at`),
  KEY `idx_session_service_audit_time` (`occurred_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
