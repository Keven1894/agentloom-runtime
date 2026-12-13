-- Which device token wrote a checkpoint (the SQLite form of mysql/026_session_source_token.sql).
--
-- The local SQLite store has no session service and no transcript archive, so only the checkpoint
-- table carries the column, and it stays NULL there: the service that fills it requires MySQL. The
-- column exists so the two stores keep the same checkpoint shape.

ALTER TABLE session_checkpoints ADD COLUMN source_token_id TEXT;
