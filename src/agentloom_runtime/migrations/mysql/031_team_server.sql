-- The team server (agentloom_runtime.teamserver): read marks for messages, emailed codes, web sign-ins.
--
-- * message_reads      per member: the last reply of a thread it was told about, kept on the server so
--                      every computer of one person agrees.
-- * team_codes         an emailed code: a device registration or a web sign-in. Only a hash is stored.
--                      `member` is what the caller typed; `mailed` is 1 only when it named a member.
-- * team_web_sessions  a browser signed in to the web page. Only the hash of its cookie is stored.
--
-- Times are epoch seconds. Old code never reads these tables.

SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS `message_reads` (
  `agent_id`      VARCHAR(191) NOT NULL,
  `message_id`    VARCHAR(191) NOT NULL,
  `last_reply_id` BIGINT       NOT NULL DEFAULT 0,
  `seen_at`       BIGINT       NOT NULL,
  PRIMARY KEY (`agent_id`, `message_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS `team_codes` (
  `code_id`     CHAR(32)     NOT NULL,
  `kind`        VARCHAR(16)  NOT NULL,
  `member`      VARCHAR(191) NOT NULL,
  `subject`     VARCHAR(128) NOT NULL,
  `code_sha256` CHAR(64)     NOT NULL,
  `network`     VARCHAR(64)  NOT NULL,
  `mailed`      TINYINT      NOT NULL DEFAULT 0,
  `attempts`    INT          NOT NULL DEFAULT 0,
  `created_at`  BIGINT       NOT NULL,
  `expires_at`  BIGINT       NOT NULL,
  `used_at`     BIGINT       NULL,
  PRIMARY KEY (`code_id`),
  KEY `idx_team_codes_time` (`created_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS `team_web_sessions` (
  `session_sha256` CHAR(64)     NOT NULL,
  `member`         VARCHAR(191) NOT NULL,
  `created_at`     BIGINT       NOT NULL,
  `last_seen_at`   BIGINT       NOT NULL,
  `idle_seconds`   BIGINT       NOT NULL,
  `expires_at`     BIGINT       NOT NULL,
  `revoked_at`     BIGINT       NULL,
  `network`        VARCHAR(64)  NOT NULL,
  `browser`        VARCHAR(64)  NULL,
  PRIMARY KEY (`session_sha256`),
  KEY `idx_team_web_member` (`member`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
