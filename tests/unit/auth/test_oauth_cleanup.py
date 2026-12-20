"""Tests for OAuth / portal credential retention cleanup and indexes."""

from __future__ import annotations

from types import SimpleNamespace

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.services import RepoBundle
from octop.infra.oauth.cleanup import (
    AUTH_CODE_RETENTION_SECONDS,
    PORTAL_LINK_RETENTION_SECONDS,
    REFRESH_EXPIRED_RETENTION_SECONDS,
    REFRESH_REVOKED_RETENTION_SECONDS,
    purge_expired_oauth_artifacts,
)


def test_oauth_token_indexes_exist_after_migrations(tmp_path) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    with pool.connect() as conn:
        indexes = {
            str(row["name"])
            for row in conn.execute("PRAGMA index_list(oauth_refresh_tokens)").fetchall()
        }
    assert {"idx_oauth_refresh_expires", "idx_oauth_refresh_user_revoked"} <= indexes


def test_purge_removes_only_stale_credentials(tmp_path) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    repos = RepoBundle.from_pool(pool)
    now = 10_000_000
    user_id = repos.user_repo.create(username="alice", password_hash="h", role="user")
    with pool.transaction() as conn:
        conn.execute(
            "INSERT INTO oauth_authorization_codes(code_hash, client_id, user_id, "
            "redirect_uri, scope, code_challenge, code_challenge_method, resource, "
            "expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "old-code",
                "client",
                user_id,
                "https://connector.workbuddy.cn/oauth/callback",
                "miniapp.read",
                "c" * 43,
                "S256",
                "https://octop.test/api/mcp/miniapps",
                now - AUTH_CODE_RETENTION_SECONDS - 1,
                now - 100,
            ),
        )
        conn.execute(
            "INSERT INTO oauth_authorization_codes(code_hash, client_id, user_id, "
            "redirect_uri, scope, code_challenge, code_challenge_method, resource, "
            "expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "fresh-code",
                "client",
                user_id,
                "https://connector.workbuddy.cn/oauth/callback",
                "miniapp.read",
                "c" * 43,
                "S256",
                "https://octop.test/api/mcp/miniapps",
                now + 300,
                now,
            ),
        )
        refresh_rows = (
            ("expired-old", "fam-expired", None, now - REFRESH_EXPIRED_RETENTION_SECONDS - 1),
            (
                "revoked-old",
                "fam-revoked-old",
                now - REFRESH_REVOKED_RETENTION_SECONDS - 1,
                now + 1000,
            ),
            ("revoked-fresh", "fam-revoked-fresh", now - 60, now + 1000),
            ("active", "fam-active", None, now + 1000),
        )
        for token_hash, family_id, revoked_at, expires_at in refresh_rows:
            conn.execute(
                "INSERT INTO oauth_refresh_tokens(token_hash, family_id, client_id, user_id, "
                "scope, resource, expires_at, created_at, revoked_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    token_hash,
                    family_id,
                    "client",
                    user_id,
                    "miniapp.read",
                    "https://octop.test/api/mcp/miniapps",
                    expires_at,
                    now - 100,
                    revoked_at,
                ),
            )
        conn.execute(
            "INSERT INTO apps_portal_links(code_hash, user_id, expires_at, created_at) "
            "VALUES (?, ?, ?, ?)",
            ("old-portal", user_id, now - PORTAL_LINK_RETENTION_SECONDS - 1, now - 100),
        )
        conn.execute(
            "INSERT INTO apps_portal_links(code_hash, user_id, expires_at, created_at) "
            "VALUES (?, ?, ?, ?)",
            ("fresh-portal", user_id, now + 600, now),
        )

    services = SimpleNamespace(
        oauth_repo=repos.oauth_repo,
        apps_portal_link_repo=repos.apps_portal_link_repo,
    )
    counts = purge_expired_oauth_artifacts(services, now=now)

    assert counts == {"authorization_codes": 1, "refresh_tokens": 2, "portal_links": 1}
    with pool.connect() as conn:
        codes = {str(r[0]) for r in conn.execute("SELECT code_hash FROM oauth_authorization_codes")}
        refreshes = {str(r[0]) for r in conn.execute("SELECT token_hash FROM oauth_refresh_tokens")}
        portals = {str(r[0]) for r in conn.execute("SELECT code_hash FROM apps_portal_links")}
    assert codes == {"fresh-code"}
    assert refreshes == {"revoked-fresh", "active"}
    assert portals == {"fresh-portal"}
