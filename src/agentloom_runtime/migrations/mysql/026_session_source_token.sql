-- Which device token wrote a checkpoint or a transcript.
--
-- A person who works on two computers has one session-service token per computer; the token's
-- `note` names the device (`device:laptop-b`). `session_service_audit` already records the
-- `token_id` of every call, but joining it to a checkpoint by timestamp is fragile, and the only
-- origin a checkpoint carried was the client-reported `host_hint` / `ide_hint`, which drift: one
-- laptop reports different host names on different networks, two machines can share a name.
--
-- `source_token_id` is filled by the SERVICE from the authenticated principal; a value sent by a
-- client is ignored. A client that talks to the database directly (no service) leaves it NULL, and
-- so does every row written before this migration. NULL means "origin unknown", never "no origin".
--
-- Deliberately no foreign key to `session_service_tokens`: a revoked or purged token must not hide
-- or block the history it wrote. The column is provenance only; no lookup filters on it and it
-- grants nothing.
--
-- Requires 023_session_service.sql (the token table the value refers to).
--
-- Ordering: additive and nullable, so older runtimes keep working against the migrated database
-- (their statements name their columns). Apply it BEFORE deploying a service that stamps the
-- column; a stamping service against an unmigrated database fails its checkpoint writes.

SET NAMES utf8mb4;

ALTER TABLE `session_checkpoints`
  ADD COLUMN `source_token_id` VARCHAR(32) NULL;

ALTER TABLE `session_transcripts`
  ADD COLUMN `source_token_id` VARCHAR(32) NULL;
