-- Service shell: caller tokens and a decision audit (agentloom_runtime.service).
--
-- A service authenticates every call with a token and decides it by the caller's
-- class, scopes and the tool's effect. Only the SHA-256 of a token's secret is
-- stored; the plaintext is shown once, when the token is issued.
--
-- * token_id     the id embedded in the token (als_<token_id>_<secret>), or a
--                generated id for an imported legacy token, which is found by
--                its hash (secret_sha256 is unique).
-- * caller_class who the caller is, e.g. operator, worker, service.
-- * audience     the service the token is for; another service refuses it.
--
-- The audit records every decision, including "would_deny" while a service runs
-- in observe mode. Old code never reads these tables.

SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS `service_tokens` (
  `token_id` VARCHAR(32) NOT NULL,
  `agent` VARCHAR(191) NOT NULL,
  `caller_class` VARCHAR(32) NOT NULL,
  `scopes` VARCHAR(512) NOT NULL DEFAULT '',
  `audience` VARCHAR(64) NOT NULL,
  `secret_sha256` CHAR(64) NOT NULL,
  `created_at` DATETIME NULL DEFAULT CURRENT_TIMESTAMP,
  `expires_at` DATETIME NULL,
  `revoked_at` DATETIME NULL,
  `last_used_at` DATETIME NULL,
  `note` VARCHAR(512) NULL,
  PRIMARY KEY (`token_id`),
  UNIQUE KEY `uq_service_tokens_secret` (`secret_sha256`),
  KEY `idx_service_tokens_agent` (`agent`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS `service_audit` (
  `audit_id` CHAR(32) NOT NULL,
  `occurred_at` DATETIME NOT NULL,
  `audience` VARCHAR(64) NULL,
  `token_id` VARCHAR(32) NULL,
  `agent` VARCHAR(191) NULL,
  `caller_class` VARCHAR(32) NOT NULL,
  `tool` VARCHAR(128) NOT NULL,
  `effect` VARCHAR(16) NULL,
  `decision` VARCHAR(16) NOT NULL,
  `reason` VARCHAR(512) NULL,
  `mode` VARCHAR(16) NOT NULL,
  PRIMARY KEY (`audit_id`),
  KEY `idx_service_audit_time` (`occurred_at`),
  KEY `idx_service_audit_decision` (`decision`, `occurred_at`),
  KEY `idx_service_audit_agent_time` (`agent`, `occurred_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
