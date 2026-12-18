-- Schema v61: per-replica agent runtime state and shared desired state.
-- Tables/columns are created by the idempotent migration handler; this file mirrors the schema.

ALTER TABLE agents ADD COLUMN IF NOT EXISTS desired_state TEXT NOT NULL DEFAULT 'running';
UPDATE agents SET desired_state = 'stopped' WHERE last_state = 'stopped';

CREATE TABLE IF NOT EXISTS agent_instance_state (
  agent_id    TEXT NOT NULL,
  instance_id TEXT NOT NULL,
  state       TEXT NOT NULL,
  last_error  TEXT,
  updated_at  INTEGER NOT NULL,
  PRIMARY KEY (agent_id, instance_id)
);

CREATE INDEX IF NOT EXISTS idx_agent_instance_state_instance
  ON agent_instance_state(instance_id);

ALTER TABLE hitl_pending ADD COLUMN IF NOT EXISTS owner_instance_id TEXT;
ALTER TABLE hitl_pending ADD COLUMN IF NOT EXISTS lease_until INTEGER;

CREATE INDEX IF NOT EXISTS idx_hitl_pending_owner_lease
  ON hitl_pending(status, lease_until);

UPDATE _schema_version SET version = 61;
