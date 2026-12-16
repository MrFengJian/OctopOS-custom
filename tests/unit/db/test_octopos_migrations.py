"""OctopOS fork migrations run in their own namespace and adopt legacy DBs."""

from __future__ import annotations

from pathlib import Path

import octop.infra.db.migrate as migrate
from octop.infra.db.migrate import _max_discovered_version, run_migrations
from octop.infra.db.octopos_migrations import (
    NAMESPACE,
    adopt_legacy_layout,
    apply_octopos_migrations,
    current_version,
)
from octop.infra.db.pool import SqlitePool


def _core_version(db: SqlitePool) -> int:
    with db.connect() as conn:
        return int(conn.execute("SELECT version FROM _schema_version").fetchone()[0])


def _has_table(db: SqlitePool, name: str) -> bool:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
    return row is not None


def _fresh(tmp_path: Path) -> SqlitePool:
    db = SqlitePool(tmp_path / "octop.db")
    run_migrations(db)
    return db


def test_fresh_install_uses_both_streams(tmp_path: Path) -> None:
    db = _fresh(tmp_path)
    assert current_version(db) == 53
    assert _has_table(db, "light_apps")
    # Core stays at upstream's max; the fork's 025-053 are namespace-owned.
    assert _core_version(db) == _max_discovered_version("sqlite")
    assert _core_version(db) < 53


def test_second_run_is_idempotent(tmp_path: Path) -> None:
    db = _fresh(tmp_path)
    run_migrations(db)
    assert current_version(db) == 53
    assert _core_version(db) == _max_discovered_version("sqlite")


def test_adopts_legacy_fork_watermark(tmp_path: Path) -> None:
    db = _fresh(tmp_path)
    # Simulate a pre-split database: fork numbers live in _schema_version and
    # there is no extension watermark yet.
    with db.connect() as conn:
        conn.execute("DROP TABLE _extension_schema")
        conn.execute("UPDATE _schema_version SET version = 52")

    adopt_legacy_layout(db)
    assert current_version(db) == 52
    assert _core_version(db) == 21

    run_migrations(db)
    assert current_version(db) == 53
    assert _core_version(db) == _max_discovered_version("sqlite")


def test_adoption_is_noop_without_fork_tables(tmp_path: Path) -> None:
    db = SqlitePool(tmp_path / "empty.db")
    with db.connect() as conn:
        conn.execute("CREATE TABLE _schema_version (version INTEGER NOT NULL)")
        conn.execute("INSERT INTO _schema_version(version) VALUES (52)")
    adopt_legacy_layout(db)
    assert current_version(db) == 0
    assert _core_version(db) == 52


def test_apply_is_idempotent(tmp_path: Path) -> None:
    db = _fresh(tmp_path)
    assert apply_octopos_migrations(db) == 53
    assert apply_octopos_migrations(db) == 53
    assert NAMESPACE == "octopos"


def test_core_version_above_split_runs_its_sql(tmp_path: Path, monkeypatch) -> None:
    """A future upstream 030 must run its file, not a fork version branch.

    Fork 025-053 live in the ``octopos`` namespace; a leftover ``version ==``
    branch in the core loop would execute fork helpers for upstream's next
    migration and advance the watermark without applying its SQL.
    """
    db = _fresh(tmp_path)
    probe = tmp_path / "030_collision_probe.sql"
    probe.write_text(
        "CREATE TABLE collision_probe (id INTEGER PRIMARY KEY);\n"
        "UPDATE _schema_version SET version = 30;\n",
        encoding="utf-8",
    )
    original = migrate._discover
    monkeypatch.setattr(
        migrate,
        "_discover",
        lambda dialect: [*original(dialect), (30, probe)],
    )

    run_migrations(db)

    assert _has_table(db, "collision_probe")
    assert _core_version(db) == 30
    assert current_version(db) == 53


def test_pinned_postgres_helpers_share_one_connection() -> None:
    """Nested ensure-helper connects must see an uncommitted CREATE (PG pool
    would otherwise hand them a different connection; SQLite-only tests miss it)."""
    from contextlib import contextmanager

    from octop.infra.db.octopos_migrations import _PinnedPostgresDatabase

    class _FakeConn:
        @contextmanager
        def transaction(self):
            yield self

    conn = _FakeConn()
    pinned = _PinnedPostgresDatabase(conn)
    assert pinned.dialect == "postgresql"
    with pinned.connect() as outer:
        with pinned.connect() as inner:
            assert outer is conn and inner is conn
        with pinned.transaction() as tx:
            assert tx is conn
