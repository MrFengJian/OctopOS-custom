-- Schema v53: HA multi-replica leases/state tables and delivery single-flight index.
-- Tables are created by the idempotent migration handler; this file mirrors the schema.

CREATE TABLE IF NOT EXISTS system_job_runs (
  job_id      TEXT PRIMARY KEY,
  next_due_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS proactive_care_state (
  agent_id        TEXT PRIMARY KEY,
  next_allowed_at INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS instance_presence (
  instance_id  TEXT PRIMARY KEY,
  last_seen_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS job_claims (
  job_key           TEXT PRIMARY KEY,
  owner_instance_id TEXT NOT NULL,
  lease_until       INTEGER NOT NULL
);

ALTER TABLE team_waits ADD COLUMN IF NOT EXISTS owner_instance_id TEXT;

CREATE INDEX IF NOT EXISTS idx_external_deliveries_target_delivering
  ON external_deliveries(target_type, target_id)
  WHERE status = 'delivering';

UPDATE _schema_version SET version = 53;
