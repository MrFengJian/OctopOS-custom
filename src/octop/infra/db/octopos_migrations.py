"""OctopOS-owned migrations, kept outside Octop's core migration numbering.

Our feature branch added schema 025-052 on top of upstream v1.0.2. Upstream
v1.0.3b8 introduced 022-026 with overlapping numbers, so the fork's files now
run as an extension namespace (``octopos``) with their own watermark in
``_extension_schema``. Core migrations keep upstream's numbering.

Legacy fork databases recorded 025-052 in ``_schema_version`` while upstream
022-026 were never applied. :func:`adopt_legacy_layout` rewinds the core
watermark to the fork base (21) and moves the recorded value to the extension
watermark; the core runner then applies upstream's idempotent 022-026 helpers.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from octop.infra.db.extension_migrations import ExtensionMigrations, apply, discover

logger = logging.getLogger(__name__)

NAMESPACE = "octopos"
MIGRATIONS_DIR = Path(__file__).with_name("octopos_migrations")

# Highest core migration in upstream v1.0.2, the commit our fork branched from.
FORK_CORE_BASE = 21

# Extension 025 is the first fork migration; lower values are not our layout.
MIN_FORK_VERSION = 25

_CREATE_TABLE = (
    "CREATE TABLE IF NOT EXISTS _extension_schema ("
    "namespace TEXT PRIMARY KEY, version INTEGER NOT NULL)"
)
_PG_ADOPT_LOCK_KEY = 0x6F63746F5F61646F  # "octop_ado"


def _placeholder(db: Any) -> str:
    return "%s" if db.dialect == "postgresql" else "?"


def _table_exists(db: Any, table: str) -> bool:
    with db.connect() as conn:
        if db.dialect == "postgresql":
            row = conn.execute(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = current_schema() AND table_name = ?",
                (table,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
    return row is not None


def _read_int(conn: Any, sql: str, params: tuple[Any, ...]) -> int | None:
    row = conn.execute(sql, params).fetchone()
    if row is None:
        return None
    return int(row["version"] if isinstance(row, Mapping) else row[0])


def current_version(db: Any) -> int:
    """The ``octopos`` namespace watermark (0 when never applied)."""
    if not _table_exists(db, "_extension_schema"):
        return 0
    with db.connect() as conn:
        value = _read_int(
            conn,
            f"SELECT version FROM _extension_schema WHERE namespace = {_placeholder(db)}",
            (NAMESPACE,),
        )
    return 0 if value is None else value


def effective_current_version(db: Any) -> int:
    """Highest applied version across core and the ``octopos`` namespace."""
    core = 0
    if _table_exists(db, "_schema_version"):
        with db.connect() as conn:
            value = _read_int(conn, "SELECT version FROM _schema_version", ())
        core = 0 if value is None else value
    return max(core, current_version(db))


def max_discovered_version(dialect: str) -> int:
    """Highest OctopOS fork migration known to this build for *dialect*."""
    return max((version for version, _ in discover(MIGRATIONS_DIR, dialect)), default=0)


def max_supported_version(dialect: str) -> int:
    """Highest version this build can migrate to (core or fork)."""
    from octop.infra.db.migrate import _max_discovered_version

    return max(_max_discovered_version(dialect), max_discovered_version(dialect))


def adopt_legacy_layout(db: Any) -> None:
    """One-time conversion of a pre-split OctopOS database.

    Only acts when ``light_apps`` exists and ``_schema_version`` still carries
    a fork migration number (>= 25) while ``_extension_schema`` has no
    ``octopos`` row. Runs before the core migration loop so upstream 022-026
    are not skipped by the old high watermark.
    """
    if not _table_exists(db, "light_apps"):
        return

    with db.transaction() as conn:
        if db.dialect == "postgresql":
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (_PG_ADOPT_LOCK_KEY,))
        conn.execute(_CREATE_TABLE)
        existing = _read_int(
            conn,
            f"SELECT version FROM _extension_schema WHERE namespace = {_placeholder(db)}",
            (NAMESPACE,),
        )
        if existing is not None:
            return
        core = _read_int(conn, "SELECT version FROM _schema_version", ())
        if core is None or core < MIN_FORK_VERSION:
            return
        p = _placeholder(db)
        conn.execute(f"UPDATE _schema_version SET version = {p}", (FORK_CORE_BASE,))
        conn.execute(
            f"INSERT INTO _extension_schema (namespace, version) VALUES ({p}, {p})",
            (NAMESPACE, core),
        )
    logger.info(
        "octopos migrations: adopted legacy layout (core=%s, %s=%s)",
        FORK_CORE_BASE,
        NAMESPACE,
        core,
    )


class _PinnedPostgresDatabase:
    """Route every ``connect()``/``transaction()`` through one connection.

    The idempotent helpers behind the extension handlers were written against
    SQLite's single shared connection: ``_ensure_light_apps_schema`` creates a
    table in one ``connect()`` block and ``_ensure_column`` then opens a nested
    ``connect()`` that must see the uncommitted CREATE. A PostgreSQL pool hands
    the nested call a different connection, so the table is invisible and the
    ALTER fails on a fresh database. Pinning restores SQLite's read-your-writes
    behaviour for the duration of one namespace's migration run.
    """

    dialect = "postgresql"

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    @contextmanager
    def connect(self) -> Iterator[Any]:
        yield self._conn

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        with self._conn.transaction():
            yield self._conn

    def close(self) -> None:
        """The caller owns the pinned connection; closing is a no-op here."""


def apply_octopos_migrations(db: Any) -> int:
    """Apply pending OctopOS migrations; return the namespace watermark."""
    # Imported lazily: migrate imports this module, and the helpers live there.
    from octop.infra.db.migrate import _OCTOPOS_MIGRATION_HANDLERS

    spec = ExtensionMigrations(NAMESPACE, MIGRATIONS_DIR)
    if db.dialect == "postgresql":
        with db.connect() as conn:
            return apply(_PinnedPostgresDatabase(conn), spec, handlers=_OCTOPOS_MIGRATION_HANDLERS)
    return apply(db, spec, handlers=_OCTOPOS_MIGRATION_HANDLERS)
