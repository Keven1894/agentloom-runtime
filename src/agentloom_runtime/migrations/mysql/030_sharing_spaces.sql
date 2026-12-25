-- Who may read which item in a team of instances (agentloom_runtime.kg.spaces).
--
-- * sharing_space    a group: a name and the instance that made it. Company-wide and one-person sharing
--                    need no row here.
-- * sharing_member   the instances in a group. Leaving deletes the row; the audit keeps the history.
-- * sharing_label    one audience of one item: a person, a group or the company. An item with no live
--                    row is private to its owner.
-- * sharing_audit    every change and every refusal.
--
-- Identifiers compare exactly (utf8mb4_bin): two ids that differ only by case are two items.
-- Old code never reads these tables.

SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS `sharing_space` (
  `space_id`       VARCHAR(64)  NOT NULL,
  `owner_instance` VARCHAR(64)  NOT NULL,
  `name`           VARCHAR(191) NOT NULL,
  `created_at`     DATETIME(3)  NOT NULL,
  `archived_at`    DATETIME(3)  NULL,
  PRIMARY KEY (`space_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS `sharing_member` (
  `space_id`        VARCHAR(64)  NOT NULL,
  `member_instance` VARCHAR(64)  NOT NULL,
  `added_by`        VARCHAR(191) NULL,
  `added_at`        DATETIME(3)  NOT NULL,
  PRIMARY KEY (`space_id`, `member_instance`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS `sharing_label` (
  `owner_instance` VARCHAR(64)  NOT NULL,
  `item_kind`      VARCHAR(16)  NOT NULL,
  `item_id`        VARCHAR(191) NOT NULL,
  `audience_kind`  VARCHAR(8)   NOT NULL,
  `audience_id`    VARCHAR(64)  NOT NULL,
  `note`           VARCHAR(512) NULL,
  `set_by`         VARCHAR(191) NULL,
  `set_at`         DATETIME(3)  NOT NULL,
  `expires_at`     DATETIME(3)  NULL,
  PRIMARY KEY (`owner_instance`, `item_kind`, `item_id`, `audience_kind`, `audience_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS `sharing_audit` (
  `id`      BIGINT       NOT NULL AUTO_INCREMENT,
  `at`      DATETIME(3)  NOT NULL,
  `actor`   VARCHAR(191) NOT NULL,
  `action`  VARCHAR(32)  NOT NULL,
  `target`  VARCHAR(255) NOT NULL,
  `outcome` VARCHAR(16)  NOT NULL,
  `detail`  TEXT         NULL,
  PRIMARY KEY (`id`),
  KEY `idx_sharing_audit_actor` (`actor`, `id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
