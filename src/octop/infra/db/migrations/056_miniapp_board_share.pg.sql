-- Schema v56: public MiniApp workbench boards.
-- Only the SHA-256 of the bearer token is stored; the token is shown once.

ALTER TABLE miniapp_boards ADD COLUMN share_token_hash TEXT;
ALTER TABLE miniapp_boards ADD COLUMN share_created_at INTEGER;

CREATE UNIQUE INDEX IF NOT EXISTS uq_miniapp_boards_share
  ON miniapp_boards(share_token_hash)
  WHERE share_token_hash IS NOT NULL;

UPDATE _schema_version SET version = 56;
