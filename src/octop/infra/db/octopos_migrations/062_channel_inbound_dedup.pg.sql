-- Schema v62: cross-replica inbound message idempotency ledger.
-- Table is created by the idempotent migration handler; this file mirrors the schema.

CREATE TABLE IF NOT EXISTS channel_inbound_dedup (
  channel_id        TEXT NOT NULL,
  message_key       TEXT NOT NULL,
  status            TEXT NOT NULL,
  owner_instance_id TEXT,
  owner_token       TEXT,
  lease_until       INTEGER,
  first_seen_at     INTEGER NOT NULL,
  processed_at      INTEGER,
  expires_at        INTEGER NOT NULL,
  PRIMARY KEY (channel_id, message_key)
);

CREATE INDEX IF NOT EXISTS idx_channel_inbound_dedup_expires
  ON channel_inbound_dedup(expires_at);

UPDATE _schema_version SET version = 62;
