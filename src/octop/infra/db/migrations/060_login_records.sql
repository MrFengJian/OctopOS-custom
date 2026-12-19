-- Schema v60: successful user login records (timestamp and client IP).
-- Older rows are pruned according to ``login_record_retention_days`` (default 15).

CREATE TABLE IF NOT EXISTS login_records (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  ip      TEXT NOT NULL,
  ts      INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_login_records_user_ts
  ON login_records(user_id, ts DESC);

CREATE INDEX IF NOT EXISTS idx_login_records_ts
  ON login_records(ts);

UPDATE _schema_version SET version = 60;
