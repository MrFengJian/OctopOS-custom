"""Open a database pool from process configuration."""

from __future__ import annotations

from pathlib import Path

from octop.config import OctopConfig, database_env_configured
from octop.infra.db.pool import DatabasePool, PostgresPool, SqlitePool
from octop.infra.utils.paths import PathLayout


def resolve_sqlite_db_path(config: OctopConfig, paths: PathLayout) -> Path:
    """Return the SQLite file path that ``open_database`` would use for sqlite."""
    db_cfg = config.database
    if config.database_in_file or database_env_configured():
        return db_cfg.resolve_sqlite_path(paths.root)
    return paths.db


def should_defer_control_plane_db(config: OctopConfig, paths: PathLayout) -> bool:
    """True when first-run setup should delay opening the control-plane DB.

    Defer only for greenfield SQLite installs with no existing DB file and no
    ``OCTOP_DATABASE_*`` / PostgreSQL configuration. Password verification and
    early wizard steps then run without a pool.
    """
    if config.database.is_postgresql:
        return False
    if database_env_configured():
        return False
    return not resolve_sqlite_db_path(config, paths).exists()


def open_database(config: OctopConfig, paths: PathLayout) -> DatabasePool:
    """Return a DB pool for the configured driver.

    When ``config.json`` has no ``database`` section and no ``OCTOP_DATABASE_*``
    env overrides are set, falls back to ``paths.db`` (legacy layout).
    """
    db_cfg = config.database
    from octop.infra.db.pg_runtime import assert_postgres_runtime_supported  # noqa: PLC0415
    from octop.infra.ha import assert_ha_database_supported  # noqa: PLC0415

    assert_ha_database_supported(db_cfg)
    assert_postgres_runtime_supported(db_cfg)
    if db_cfg.is_postgresql:
        return PostgresPool(
            db_cfg.postgresql_conninfo(),
            min_size=db_cfg.pool_min_size,
            max_size=db_cfg.pool_max_size,
            connect_timeout_seconds=db_cfg.connect_timeout_seconds,
            statement_timeout_ms=db_cfg.statement_timeout_ms,
            lock_timeout_ms=db_cfg.lock_timeout_ms,
            idle_in_transaction_timeout_ms=db_cfg.idle_in_transaction_timeout_ms,
            pooling_mode=db_cfg.pooling_mode,
            session_conninfo=db_cfg.postgresql_session_conninfo(),
        )

    return SqlitePool(resolve_sqlite_db_path(config, paths))
