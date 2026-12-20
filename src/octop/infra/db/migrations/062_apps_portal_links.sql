-- Schema v62: one-time passwordless apps-portal login links.

CREATE TABLE IF NOT EXISTS apps_portal_links (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  code_hash   TEXT NOT NULL UNIQUE,
  user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  expires_at  INTEGER NOT NULL,
  consumed_at INTEGER,
  created_at  INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_apps_portal_links_expires
  ON apps_portal_links(expires_at);

UPDATE _schema_version SET version = 62;
