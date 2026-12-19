-- Schema v64: encrypted connector CLI login-state snapshots shared across replicas.

CREATE TABLE IF NOT EXISTS connector_cli_state (
  kind                TEXT NOT NULL,
  state_key           TEXT NOT NULL,
  blob                BYTEA NOT NULL,
  digest              TEXT NOT NULL,
  revision            INTEGER NOT NULL DEFAULT 1,
  size_bytes          INTEGER NOT NULL DEFAULT 0,
  owner_user_id       INTEGER,
  updated_by_instance TEXT,
  updated_at          INTEGER NOT NULL,
  PRIMARY KEY (kind, state_key)
);

UPDATE _schema_version SET version = 64;
