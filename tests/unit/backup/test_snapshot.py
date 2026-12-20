"""Unit tests for SQLite snapshot helpers."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from octop.infra.backup.snapshot import (
    capture_jwt_secret_from_pool,
    remap_ownership_to_user,
    restore_jwt_secret_into_pool,
    snapshot_sqlite_file,
)
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.users import UserRepo


@pytest.mark.skipif(os.name == "nt", reason="Windows disallows '?' in path names")
def test_snapshot_sqlite_file_with_special_chars_in_path(tmp_path: Path) -> None:
    """Paths containing URI metacharacters must not alter connect options."""
    tricky_dir = tmp_path / "dir?mode=memory"
    tricky_dir.mkdir()
    source = tricky_dir / "data.db"
    with sqlite3.connect(source) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES ('ok')")

    dest = tmp_path / "backup.db"
    snapshot_sqlite_file(source, dest)

    with sqlite3.connect(dest) as conn:
        row = conn.execute("SELECT v FROM t").fetchone()
    assert row is not None
    assert row[0] == "ok"


def test_jwt_secret_capture_and_restore(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    secret = b"session-jwt-secret-value-32bytes!!"

    assert capture_jwt_secret_from_pool(pool) is None

    with pool.connect() as conn:
        conn.execute(
            "INSERT INTO secrets(k, v, created_at) VALUES (?, ?, ?)",
            ("jwt", secret, 1),
        )
    assert capture_jwt_secret_from_pool(pool) == secret

    # Overwrite with a foreign secret, then restore the captured one.
    with pool.connect() as conn:
        conn.execute("UPDATE secrets SET v = ? WHERE k = ?", (b"foreign", "jwt"))
    restore_jwt_secret_into_pool(pool, secret)
    assert capture_jwt_secret_from_pool(pool) == secret

    # Insert path when the row is missing after a restore wipe.
    with pool.connect() as conn:
        conn.execute("DELETE FROM secrets WHERE k = ?", ("jwt",))
    restore_jwt_secret_into_pool(pool, secret)
    assert capture_jwt_secret_from_pool(pool) == secret
    pool.close()


def test_remap_ownership_includes_oauth_and_portal_tables(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    users = UserRepo(pool)
    old_owner = users.create(username="old-owner", password_hash="h", role="user")
    new_owner = users.create(username="new-owner", password_hash="h", role="user")
    with pool.transaction() as conn:
        conn.execute(
            "INSERT INTO oauth_authorization_codes(code_hash, client_id, user_id, "
            "redirect_uri, scope, code_challenge, code_challenge_method, resource, "
            "expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "code-hash",
                "client",
                old_owner,
                "https://example.test/cb",
                "miniapp.read",
                "c" * 43,
                "S256",
                "https://example.test/api/mcp/miniapps",
                1,
                1,
            ),
        )
        conn.execute(
            "INSERT INTO oauth_refresh_tokens(token_hash, family_id, client_id, user_id, "
            "scope, resource, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "refresh-hash",
                "family-1",
                "client",
                old_owner,
                "miniapp.read",
                "https://example.test/api/mcp/miniapps",
                1,
                1,
            ),
        )
        conn.execute(
            "INSERT INTO apps_portal_links(code_hash, user_id, expires_at, created_at) "
            "VALUES (?, ?, ?, ?)",
            ("portal-hash", old_owner, 1, 1),
        )

    result = remap_ownership_to_user(pool, new_owner)
    assert result["old_user_ids"] == 1
    with pool.connect() as conn:
        for table, column in (
            ("oauth_authorization_codes", "user_id"),
            ("oauth_refresh_tokens", "user_id"),
            ("apps_portal_links", "user_id"),
        ):
            assert conn.execute(f"SELECT {column} FROM {table}").fetchone()[0] == new_owner
    pool.close()
