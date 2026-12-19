-- Schema v63: cross-replica owner command queue and streamed command events.

CREATE TABLE IF NOT EXISTS replica_commands (
  command_id         TEXT PRIMARY KEY,
  kind               TEXT NOT NULL,
  target_instance_id TEXT NOT NULL,
  payload_json       TEXT NOT NULL,
  status             TEXT NOT NULL,
  created_at         INTEGER NOT NULL,
  claimed_at         INTEGER,
  finished_at        INTEGER,
  expires_at         INTEGER NOT NULL,
  error              TEXT
);

CREATE INDEX IF NOT EXISTS idx_replica_commands_target
  ON replica_commands(target_instance_id, status, created_at);

CREATE TABLE IF NOT EXISTS replica_command_events (
  command_id   TEXT NOT NULL,
  seq          INTEGER NOT NULL,
  event_type   TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  created_at   INTEGER NOT NULL,
  PRIMARY KEY (command_id, seq)
);

UPDATE _schema_version SET version = 63;
