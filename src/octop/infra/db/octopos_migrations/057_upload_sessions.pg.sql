-- Schema v57: database-backed chunked upload sessions for extension assets.

CREATE TABLE IF NOT EXISTS light_app_upload_sessions (
  upload_id      TEXT PRIMARY KEY,
  app_id         TEXT NOT NULL,
  service_id     TEXT NOT NULL,
  name           TEXT NOT NULL,
  filename       TEXT NOT NULL,
  content_type   TEXT NOT NULL,
  purpose        TEXT NOT NULL,
  size           INTEGER NOT NULL,
  actor_user_id  INTEGER NOT NULL,
  next_index     INTEGER NOT NULL DEFAULT 0,
  received       INTEGER NOT NULL DEFAULT 0,
  created_at     INTEGER NOT NULL,
  expires_at     INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_light_app_upload_sessions_created
  ON light_app_upload_sessions(created_at);

CREATE TABLE IF NOT EXISTS light_app_upload_chunks (
  upload_id    TEXT NOT NULL
    REFERENCES light_app_upload_sessions(upload_id) ON DELETE CASCADE,
  chunk_index  INTEGER NOT NULL,
  data         BYTEA NOT NULL,
  PRIMARY KEY (upload_id, chunk_index)
);

UPDATE _schema_version SET version = 57;
