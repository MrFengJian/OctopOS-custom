"""Database pools: SQLite (default) and PostgreSQL."""

from __future__ import annotations

import os
import re
import sqlite3
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from octop.infra.db.pg_runtime import apply_postgres_timeouts, connect_postgres

SQLITE_BUSY_TIMEOUT_MS = 30_000


def qmark_to_pyformat(sql: str) -> str:
    """Rewrite ``?`` placeholders to psycopg ``%s`` (no string-literal awareness)."""
    return sql.replace("?", "%s")


@runtime_checkable
class DatabasePool(Protocol):
    dialect: str

    @contextmanager
    def connect(self) -> Iterator[Any]: ...

    @contextmanager
    def transaction(self) -> Iterator[Any]: ...

    def close(self) -> None: ...


class SqlitePool:
    """Single shared SQLite connection guarded by an RLock."""

    dialect: str = "sqlite"

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        first_create = not self.path.exists()
        conn = sqlite3.connect(
            str(self.path),
            check_same_thread=False,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        # WAL + FULL fsyncs every autocommit statement. On Windows that is
        # FlushFileBuffers and dominates pytest (and the app), so only Windows
        # drops to NORMAL (SQLite's recommended WAL setting): an OS crash can
        # drop the last transaction, an application crash cannot corrupt the
        # file. Other platforms keep the default FULL.
        if os.name == "nt":
            conn.execute("PRAGMA synchronous = NORMAL")
        self._conn: sqlite3.Connection | None = conn
        self._lock = threading.RLock()
        if first_create and os.name == "posix":
            os.chmod(self.path, 0o600)

    def _live_connection(self) -> sqlite3.Connection:
        conn = self._conn
        if conn is None:
            raise sqlite3.ProgrammingError("sqlite pool is closed")
        return conn

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._live_connection()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            # BEGIN IMMEDIATE, not a deferred BEGIN. A transaction that reads first and writes
            # later only takes the write lock at that first write, so another connection — a
            # second worker process (``octop run --workers N``), or a CLI run against a running
            # server — can commit in between. SQLite then rejects our write with
            # SQLITE_BUSY_SNAPSHOT ("database is locked") *immediately*; the 5s busy timeout
            # cannot wait that out. Taking the write lock up front makes the competing writer
            # wait instead of aborting us.
            conn = self._live_connection()
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def stats(self) -> dict[str, int]:
        conn = self._conn
        return {
            "pool_size": 1 if conn is not None else 0,
            "pool_available": 1 if conn is not None else 0,
            "requests_waiting": 0,
        }

    def close(self) -> None:
        # Wait for an in-flight query. Closing the shared connection underneath
        # another thread is an access violation on Windows.
        with self._lock:
            conn = self._conn
            self._conn = None
            if conn is not None:
                if not conn.in_transaction:
                    with suppress(sqlite3.Error):
                        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.close()


class _CompatRow(Mapping[str, Any]):
    """Row that supports both ``row["col"]`` and ``row[0]`` like sqlite3.Row."""

    __slots__ = ("_columns", "_values", "_map")

    def __init__(self, columns: Sequence[str], values: Sequence[Any]) -> None:
        self._columns = tuple(columns)
        self._values = tuple(values)
        self._map = dict(zip(self._columns, self._values, strict=True))

    def __getitem__(self, key: str | int) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return self._map[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._columns)

    def __len__(self) -> int:
        return len(self._columns)

    def keys(self) -> Any:
        return self._map.keys()


def _compat_row_factory(cursor: Any) -> Any:
    fields = [d.name for d in cursor.description] if cursor.description else []

    def make(values: Sequence[Any]) -> _CompatRow:
        return _CompatRow(fields, values)

    return make


class _PgConnectionProxy:
    """Expose sqlite-like ``execute`` / ``executemany`` / ``executescript`` on a psycopg connection."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def execute(self, sql: str, params: Any = None) -> Any:
        return self._conn.execute(qmark_to_pyformat(sql), params)

    def executemany(self, sql: str, seq_of_params: Any) -> None:
        # psycopg put executemany on the cursor, not the connection; without
        # this shim the attribute lookup falls through ``__getattr__`` and
        # raises AttributeError on SQLite-shaped batch inserts (e.g.
        # care_push records on a PostgreSQL control plane).
        with self._conn.cursor() as cur:
            cur.executemany(qmark_to_pyformat(sql), seq_of_params)

    def executescript(self, sql: str) -> None:
        # Used only if something still calls it; prefer migrate splitter.
        for stmt in _split_sql_statements(sql):
            self._conn.execute(stmt)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


_SQL_STMT_RE = re.compile(r";\s*\n")


def _split_sql_statements(sql: str) -> list[str]:
    parts = [p.strip() for p in _SQL_STMT_RE.split(sql)]
    out: list[str] = []
    for part in parts:
        if not part:
            continue
        lines = part.splitlines()
        while lines and (not lines[0].strip() or lines[0].lstrip().startswith("--")):
            lines.pop(0)
        cleaned = "\n".join(lines).strip()
        if cleaned:
            out.append(cleaned)
    return out


class PostgresPool:
    dialect: str = "postgresql"

    def __init__(
        self,
        conninfo: str,
        *,
        min_size: int = 1,
        max_size: int = 8,
        connect_timeout_seconds: int = 5,
        statement_timeout_ms: int = 0,
        lock_timeout_ms: int = 0,
        idle_in_transaction_timeout_ms: int = 0,
        pooling_mode: str = "session",
        session_conninfo: str | None = None,
    ) -> None:
        from psycopg_pool import ConnectionPool

        if min_size < 1 or max_size < min_size:
            raise ValueError("PostgreSQL pool requires 1 <= min_size <= max_size")
        mode = str(pooling_mode or "session").strip().lower()
        if mode not in {"session", "transaction"}:
            raise ValueError("PostgreSQL pooling_mode must be session or transaction")
        self.conninfo = conninfo
        self.session_conninfo = session_conninfo or conninfo
        self.min_size = int(min_size)
        self.max_size = int(max_size)
        self.connect_timeout_seconds = max(1, int(connect_timeout_seconds))
        self.statement_timeout_ms = max(0, int(statement_timeout_ms))
        self.lock_timeout_ms = max(0, int(lock_timeout_ms))
        self.idle_in_transaction_timeout_ms = max(0, int(idle_in_transaction_timeout_ms))
        self.pooling_mode = mode
        self._has_timeouts = any(
            value > 0
            for value in (
                self.statement_timeout_ms,
                self.lock_timeout_ms,
                self.idle_in_transaction_timeout_ms,
            )
        )
        kwargs: dict[str, Any] = {
            "row_factory": _compat_row_factory,
            "connect_timeout": self.connect_timeout_seconds,
        }
        configure = None
        if mode == "transaction":
            # Prepared statements are session state and break under transaction
            # pooling (PgBouncer / RDS Proxy). Timeouts are applied per transaction.
            kwargs["prepare_threshold"] = None
        elif self._has_timeouts:
            configure = partial(
                apply_postgres_timeouts,
                statement_timeout_ms=self.statement_timeout_ms,
                lock_timeout_ms=self.lock_timeout_ms,
                idle_in_transaction_timeout_ms=self.idle_in_transaction_timeout_ms,
            )
        self._pool = ConnectionPool(
            conninfo=conninfo,
            min_size=self.min_size,
            max_size=self.max_size,
            kwargs=kwargs,
            configure=configure,
            open=True,
        )

    def _apply_transaction_timeouts(self, conn: Any) -> None:
        if self.pooling_mode != "transaction" or not self._has_timeouts:
            return
        apply_postgres_timeouts(
            conn,
            statement_timeout_ms=self.statement_timeout_ms,
            lock_timeout_ms=self.lock_timeout_ms,
            idle_in_transaction_timeout_ms=self.idle_in_transaction_timeout_ms,
            local=True,
        )

    @contextmanager
    def connect(self) -> Iterator[_PgConnectionProxy]:
        with self._pool.connection() as conn:
            self._apply_transaction_timeouts(conn)
            yield _PgConnectionProxy(conn)

    @contextmanager
    def transaction(self) -> Iterator[_PgConnectionProxy]:
        with self._pool.connection() as conn, conn.transaction():
            self._apply_transaction_timeouts(conn)
            yield _PgConnectionProxy(conn)

    def raw_connect(
        self, *, autocommit: bool = False, apply_timeouts: bool = False, **kwargs: Any
    ) -> Any:
        return connect_postgres(
            self,
            autocommit=autocommit,
            apply_timeouts=apply_timeouts,
            **kwargs,
        )

    def stats(self) -> dict[str, Any]:
        stats = dict(self._pool.get_stats())
        stats["pool_max_size"] = self.max_size
        return stats

    def close(self) -> None:
        self._pool.close()
