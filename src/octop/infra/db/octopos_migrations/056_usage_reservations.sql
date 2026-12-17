-- Schema v56: short-lived token-quota reservations (pre-deduction) for
-- cross-replica budget checks. Rows are settled/released with usage writes or
-- expire after their TTL.

CREATE TABLE IF NOT EXISTS usage_reservations (
  reservation_id TEXT PRIMARY KEY,
  user_id        INTEGER NOT NULL,
  tokens         INTEGER NOT NULL,
  source         TEXT NOT NULL DEFAULT '',
  created_at     INTEGER NOT NULL,
  expires_at     INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_usage_reservations_user
  ON usage_reservations(user_id, expires_at);

UPDATE _schema_version SET version = 56;
