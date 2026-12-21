-- Schema v55: indexes for the OAuth retention cleanup and admin views.
-- Created by the idempotent migration handler; this file mirrors the schema.

CREATE INDEX IF NOT EXISTS idx_oauth_refresh_expires
  ON oauth_refresh_tokens(expires_at);

CREATE INDEX IF NOT EXISTS idx_oauth_refresh_user_revoked
  ON oauth_refresh_tokens(user_id, revoked_at);
