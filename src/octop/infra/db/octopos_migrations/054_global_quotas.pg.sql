-- Schema v54: cross-replica global rate limits and concurrency slots.
-- Tables are created by the idempotent migration handler; this file mirrors the schema.

CREATE TABLE IF NOT EXISTS quota_hits (
  scope    TEXT NOT NULL,
  hit_key  TEXT NOT NULL,
  hit_at   INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_quota_hits_at ON quota_hits(hit_at);

CREATE INDEX IF NOT EXISTS idx_quota_hits_key_at
  ON quota_hits(scope, hit_key, hit_at);

CREATE TABLE IF NOT EXISTS quota_slots (
  token      TEXT PRIMARY KEY,
  scope      TEXT NOT NULL,
  slot_key   TEXT NOT NULL,
  expires_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_quota_slots_key_expires
  ON quota_slots(scope, slot_key, expires_at);

CREATE INDEX IF NOT EXISTS idx_quota_slots_expires ON quota_slots(expires_at);

UPDATE _schema_version SET version = 54;
