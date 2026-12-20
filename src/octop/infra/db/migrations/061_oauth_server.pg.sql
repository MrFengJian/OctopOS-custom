-- Schema v61: OAuth 2.1 authorization server (clients, codes, refresh tokens).
-- Tables are also created by the idempotent migration handler.

CREATE TABLE IF NOT EXISTS oauth_clients (
  client_id                  TEXT PRIMARY KEY,
  client_name                TEXT NOT NULL DEFAULT '',
  client_secret_hash         TEXT,
  redirect_uris_json         TEXT NOT NULL DEFAULT '[]',
  grant_types_json           TEXT NOT NULL DEFAULT '["authorization_code","refresh_token"]',
  response_types_json        TEXT NOT NULL DEFAULT '["code"]',
  token_endpoint_auth_method TEXT NOT NULL DEFAULT 'none',
  scope                      TEXT NOT NULL DEFAULT '',
  created_at                 INTEGER NOT NULL,
  created_ip                 TEXT NOT NULL DEFAULT '',
  disabled_at                INTEGER
);

CREATE TABLE IF NOT EXISTS oauth_authorization_codes (
  code_hash             TEXT PRIMARY KEY,
  client_id             TEXT NOT NULL,
  user_id               INTEGER NOT NULL,
  redirect_uri          TEXT NOT NULL,
  scope                 TEXT NOT NULL DEFAULT '',
  code_challenge        TEXT NOT NULL,
  code_challenge_method TEXT NOT NULL DEFAULT 'S256',
  resource              TEXT NOT NULL DEFAULT '',
  expires_at            INTEGER NOT NULL,
  consumed_at           INTEGER,
  created_at            INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_oauth_codes_expires
  ON oauth_authorization_codes(expires_at);

CREATE TABLE IF NOT EXISTS oauth_refresh_tokens (
  token_hash       TEXT PRIMARY KEY,
  family_id        TEXT NOT NULL,
  client_id        TEXT NOT NULL,
  user_id          INTEGER NOT NULL,
  scope            TEXT NOT NULL DEFAULT '',
  resource         TEXT NOT NULL DEFAULT '',
  expires_at       INTEGER NOT NULL,
  created_at       INTEGER NOT NULL,
  rotated_at       INTEGER,
  revoked_at       INTEGER,
  revoked_reason   TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_oauth_refresh_family
  ON oauth_refresh_tokens(family_id);

CREATE INDEX IF NOT EXISTS idx_oauth_refresh_client
  ON oauth_refresh_tokens(client_id);

CREATE INDEX IF NOT EXISTS idx_oauth_refresh_expires
  ON oauth_refresh_tokens(expires_at);

CREATE INDEX IF NOT EXISTS idx_oauth_refresh_user_revoked
  ON oauth_refresh_tokens(user_id, revoked_at);

UPDATE _schema_version SET version = 61;
