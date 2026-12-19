"""PostgreSQL runtime settings shared by pooled and raw connections.

Connection pools configure ``statement_timeout``, ``lock_timeout`` and
``idle_in_transaction_session_timeout`` at session level. When PostgreSQL sits
behind a transaction-level pooler (PgBouncer / RDS Proxy) session state cannot
be relied on, so those timeouts are applied with ``SET LOCAL`` per checkout and
``prepare_threshold`` is disabled; session-affine operations (LISTEN,
migrations, session advisory locks) use ``OCTOP_DATABASE_DIRECT_URL`` instead.
"""

from __future__ import annotations

import logging
import os
import threading
import weakref
from typing import Any

from octop.infra.errors import ErrorCode, OctopError

logger = logging.getLogger(__name__)
_RAW_LOCK = threading.Lock()
_RAW_CONNECTIONS: weakref.WeakSet[Any] = weakref.WeakSet()

DEFAULT_CONNECT_TIMEOUT_SECONDS = 5
DEFAULT_MIGRATION_LOCK_TIMEOUT_MS = 30_000
DEFAULT_MIGRATION_STATEMENT_TIMEOUT_MS = 240_000
MIGRATION_LOCK_TIMEOUT_ENV = "OCTOP_MIGRATION_LOCK_TIMEOUT_MS"
MIGRATION_STATEMENT_TIMEOUT_ENV = "OCTOP_MIGRATION_STATEMENT_TIMEOUT_MS"
DEFAULT_POOL_MAX_SIZE = 8
DEFAULT_SESSION_LOCK_CONNECTIONS = 4
DEFAULT_RAW_CONNECTIONS = 2
DEFAULT_ADMIN_RESERVE = 20


def _attr(target: Any, name: str, default: Any = None) -> Any:
    if isinstance(target, dict):
        return target.get(name, default)
    return getattr(target, name, default)


def _env_timeout_ms(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("env %s=%r is not an integer; using %dms", name, raw, default)
        return default
    if value < 0:
        logger.warning("env %s=%r must be >= 0; using %dms", name, raw, default)
        return default
    return value


def migration_timeouts_ms() -> tuple[int, int]:
    """Return ``(lock_timeout_ms, statement_timeout_ms)`` for migration DDL."""
    return (
        _env_timeout_ms(MIGRATION_LOCK_TIMEOUT_ENV, DEFAULT_MIGRATION_LOCK_TIMEOUT_MS),
        _env_timeout_ms(MIGRATION_STATEMENT_TIMEOUT_ENV, DEFAULT_MIGRATION_STATEMENT_TIMEOUT_MS),
    )


def apply_migration_lock_timeout(conn: Any) -> int:
    """Set session ``lock_timeout`` on the dedicated migration lock connection."""
    lock_ms, _statement_ms = migration_timeouts_ms()
    if lock_ms > 0:
        conn.execute("SELECT set_config(%s, %s, false)", ("lock_timeout", f"{lock_ms}ms"))
    return lock_ms


def apply_migration_transaction_timeouts(conn: Any) -> None:
    """Apply ``lock_timeout`` / ``statement_timeout`` with SET LOCAL semantics."""
    lock_ms, statement_ms = migration_timeouts_ms()
    if lock_ms > 0:
        conn.execute("SELECT set_config(%s, %s, true)", ("lock_timeout", f"{lock_ms}ms"))
    if statement_ms > 0:
        conn.execute(
            "SELECT set_config(%s, %s, true)",
            ("statement_timeout", f"{statement_ms}ms"),
        )


def _track_raw_connection(conn: Any) -> None:
    try:
        with _RAW_LOCK:
            _RAW_CONNECTIONS.add(conn)
    except TypeError:
        # A test double that is not weak-referenceable still works; only the metric is skipped.
        pass


def raw_connection_count() -> int:
    """Approximate number of live raw psycopg connections opened by this process."""
    with _RAW_LOCK:
        items = list(_RAW_CONNECTIONS)
    return sum(1 for conn in items if not bool(getattr(conn, "closed", False)))


def connect_timeout_for(target: Any) -> int | None:
    """Configured connect timeout in seconds, or None for legacy/mock targets."""
    raw = _attr(target, "connect_timeout_seconds")
    if raw is None:
        return None
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_CONNECT_TIMEOUT_SECONDS


def session_conninfo_for(target: Any) -> str:
    """DSN for session-affine work (direct URL when transaction pooling is on)."""
    method = getattr(target, "postgresql_session_conninfo", None)
    if callable(method):
        return str(method())
    session = _attr(target, "session_conninfo")
    if session:
        return str(session)
    conninfo = _attr(target, "conninfo")
    if conninfo:
        return str(conninfo)
    raise ValueError("PostgreSQL connection requires conninfo")


def apply_postgres_timeouts(
    conn: Any,
    *,
    statement_timeout_ms: int = 0,
    lock_timeout_ms: int = 0,
    idle_in_transaction_timeout_ms: int = 0,
    local: bool = False,
) -> None:
    """Apply PostgreSQL timeout GUCs to *conn*.

    ``local=True`` uses ``SET LOCAL`` semantics for the active transaction
    (required under transaction pooling). Session-level settings commit the
    configuration transaction so the connection returns to IDLE.
    """
    settings = [
        (name, int(value))
        for name, value in (
            ("statement_timeout", statement_timeout_ms),
            ("lock_timeout", lock_timeout_ms),
            ("idle_in_transaction_session_timeout", idle_in_transaction_timeout_ms),
        )
        if int(value) > 0
    ]
    if not settings:
        return
    for name, value in settings:
        if local:
            conn.execute("SELECT set_config(%s, %s, true)", (name, f"{value}ms"))
        else:
            conn.execute("SELECT set_config(%s, %s, false)", (name, f"{value}ms"))
    if not local and not getattr(conn, "autocommit", False):
        conn.commit()


def apply_target_timeouts(conn: Any, target: Any, *, local: bool = False) -> None:
    raw = [
        _attr(target, "statement_timeout_ms", 0),
        _attr(target, "lock_timeout_ms", 0),
        _attr(target, "idle_in_transaction_timeout_ms", 0),
    ]
    if not any(raw):
        return
    apply_postgres_timeouts(
        conn,
        statement_timeout_ms=int(raw[0] or 0),
        lock_timeout_ms=int(raw[1] or 0),
        idle_in_transaction_timeout_ms=int(raw[2] or 0),
        local=local,
    )


def connect_postgres(
    target: Any,
    *,
    autocommit: bool = False,
    apply_timeouts: bool = True,
    **kwargs: Any,
) -> Any:
    """Open a raw psycopg connection for *target* (DatabaseConfig or PostgresPool)."""
    import psycopg  # noqa: PLC0415

    conninfo = session_conninfo_for(target)
    if "connect_timeout" not in kwargs:
        timeout = connect_timeout_for(target)
        if timeout is not None:
            kwargs["connect_timeout"] = timeout
    conn = psycopg.connect(conninfo, autocommit=autocommit, **kwargs)
    _track_raw_connection(conn)
    if apply_timeouts:
        try:
            apply_target_timeouts(conn, target)
        except Exception:
            conn.close()
            raise
    return conn


def connect_postgres_dsn(
    dsn: str,
    *,
    autocommit: bool = False,
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT_SECONDS,
    **kwargs: Any,
) -> Any:
    """Open a raw psycopg connection from an already-resolved DSN."""
    import psycopg  # noqa: PLC0415

    timeout = max(1, int(connect_timeout))
    conn = psycopg.connect(dsn, autocommit=autocommit, connect_timeout=timeout, **kwargs)
    _track_raw_connection(conn)
    return conn


def assert_postgres_runtime_supported(database: Any) -> None:
    """Reject runtime configurations that cannot satisfy session-affine operations."""
    if not getattr(database, "is_postgresql", False):
        return
    mode = str(getattr(database, "pooling_mode", "session") or "session").strip().lower()
    if mode not in {"session", "transaction"}:
        raise OctopError(
            ErrorCode.INTERNAL_ERROR,
            "database.pooling_mode must be session or transaction",
            details={"pooling_mode": mode},
        )
    if mode == "transaction" and not str(getattr(database, "direct_url", "") or "").strip():
        raise OctopError(
            ErrorCode.INTERNAL_ERROR,
            "database.pooling_mode=transaction requires database.direct_url "
            "(OCTOP_DATABASE_DIRECT_URL): LISTEN, migrations and session advisory locks "
            "cannot run through a transaction pooler",
            details={"pooling_mode": mode},
        )


def estimate_connection_budget(
    *,
    replicas: int,
    pool_max_size: int = DEFAULT_POOL_MAX_SIZE,
    listen_connections: int = 1,
    session_lock_connections: int = DEFAULT_SESSION_LOCK_CONNECTIONS,
    raw_connections: int = DEFAULT_RAW_CONNECTIONS,
    migration_connections: int = 1,
    admin_reserve: int = DEFAULT_ADMIN_RESERVE,
) -> dict[str, int]:
    """Conservative cluster PostgreSQL connection budget.

    Per replica: control-plane pool + realtime LISTEN + session advisory lock
    connections + raw content/memory connections + one migration lock connection.
    Add ``admin_reserve`` for DBAs and monitoring before comparing with the
    server's ``max_connections``.
    """
    if replicas < 1:
        raise ValueError("replicas must be >= 1")
    parts = {
        "pool_max_size": max(0, int(pool_max_size)),
        "listen_connections": max(0, int(listen_connections)),
        "session_lock_connections": max(0, int(session_lock_connections)),
        "raw_connections": max(0, int(raw_connections)),
        "migration_connections": max(0, int(migration_connections)),
    }
    per_replica = sum(parts.values())
    cluster = per_replica * int(replicas)
    return {
        "replicas": int(replicas),
        **parts,
        "per_replica": per_replica,
        "cluster": cluster,
        "admin_reserve": max(0, int(admin_reserve)),
        "recommended_max_connections": cluster + max(0, int(admin_reserve)),
    }


__all__ = [
    "DEFAULT_CONNECT_TIMEOUT_SECONDS",
    "DEFAULT_POOL_MAX_SIZE",
    "apply_postgres_timeouts",
    "apply_target_timeouts",
    "assert_postgres_runtime_supported",
    "connect_postgres",
    "connect_postgres_dsn",
    "connect_timeout_for",
    "estimate_connection_budget",
    "session_conninfo_for",
]
