from __future__ import annotations

from typing import Any

from octop.infra.db.pool import _PgConnectionProxy, qmark_to_pyformat


def test_qmark_to_pyformat_replaces_placeholders():
    assert qmark_to_pyformat("SELECT * FROM t WHERE a = ? AND b = ?") == (
        "SELECT * FROM t WHERE a = %s AND b = %s"
    )


def test_qmark_to_pyformat_leaves_percent_alone():
    assert qmark_to_pyformat("SELECT %s") == "SELECT %s"


class _FakeCursor:
    def __init__(self, conn: _FakeConnection) -> None:
        self._conn = conn

    def __enter__(self) -> _FakeCursor:
        self._conn.cursor_started = True
        return self

    def __exit__(self, *args: object) -> None:
        self._conn.cursor_closed = True

    def executemany(self, sql: str, seq_of_params: Any) -> None:
        self._conn.executemany_calls.append((sql, list(seq_of_params)))


class _FakeConnection:
    """Mirrors the real psycopg API surface for the proxy.

    psycopg ``Connection`` does NOT expose ``executemany``; only the cursor
    does. Anything the proxy delegates must go through explicit methods.
    """

    def __init__(self) -> None:
        self.executemany_calls: list[tuple[str, list[Any]]] = []
        self.cursor_started = False
        self.cursor_closed = False

    def execute(self, sql: str, params: Any = None) -> Any:
        self.executemany_calls.append((sql, [params] if params else []))
        return None

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)


def test_pg_proxy_executemany_uses_cursor_and_qmark() -> None:
    fake = _FakeConnection()
    proxy = _PgConnectionProxy(fake)
    rows = [("a", 1), ("b", 2)]
    proxy.executemany("INSERT INTO t VALUES (?, ?)", rows)
    assert fake.executemany_calls == [
        ("INSERT INTO t VALUES (%s, %s)", rows),
    ]
    assert fake.cursor_started
    assert fake.cursor_closed


def test_pg_proxy_executemany_accepts_empty_seq() -> None:
    fake = _FakeConnection()
    proxy = _PgConnectionProxy(fake)
    proxy.executemany("INSERT INTO t VALUES (?)", [])
    assert fake.executemany_calls == [("INSERT INTO t VALUES (%s)", [])]


class _CapturedPool:
    def __init__(self, *, conninfo: str, **kwargs: Any) -> None:
        self.conninfo = conninfo
        self.kwargs = kwargs
        self.closed = False
        self.stats = {
            "pool_size": 2,
            "pool_available": 1,
            "requests_waiting": 0,
        }

    def get_stats(self) -> dict[str, Any]:
        return dict(self.stats)

    def close(self) -> None:
        self.closed = True


class _ConfigConnection:
    def __init__(self) -> None:
        self.autocommit = False
        self.calls: list[tuple[str, Any]] = []
        self.committed = False

    def execute(self, sql: str, params: Any = None) -> None:
        self.calls.append((sql, params))

    def commit(self) -> None:
        self.committed = True


def test_postgres_pool_passes_runtime_config_to_driver(monkeypatch: Any) -> None:
    import psycopg_pool

    from octop.infra.db.pool import PostgresPool

    monkeypatch.setattr(psycopg_pool, "ConnectionPool", _CapturedPool)
    pool = PostgresPool(
        "postgresql://app@db/octop",
        min_size=2,
        max_size=6,
        connect_timeout_seconds=7,
        statement_timeout_ms=1500,
        lock_timeout_ms=250,
        idle_in_transaction_timeout_ms=500,
        session_conninfo="postgresql://app@direct/octop",
    )
    captured: _CapturedPool = pool._pool  # type: ignore[assignment]
    assert captured.kwargs["min_size"] == 2
    assert captured.kwargs["max_size"] == 6
    assert captured.conninfo == "postgresql://app@db/octop"
    assert captured.kwargs["kwargs"]["connect_timeout"] == 7
    assert callable(captured.kwargs["configure"])
    assert pool.session_conninfo == "postgresql://app@direct/octop"
    assert pool.stats() == {
        "pool_size": 2,
        "pool_available": 1,
        "requests_waiting": 0,
        "pool_max_size": 6,
    }

    conn = _ConfigConnection()
    captured.kwargs["configure"](conn)
    assert conn.committed is True
    assert [(sql.split("(")[0], params) for sql, params in conn.calls] == [
        ("SELECT set_config", ("statement_timeout", "1500ms")),
        ("SELECT set_config", ("lock_timeout", "250ms")),
        ("SELECT set_config", ("idle_in_transaction_session_timeout", "500ms")),
    ]
    assert all("false" in sql for sql, _params in conn.calls)
    pool.close()
    assert captured.closed is True


def test_postgres_pool_transaction_pooling_disables_prepare_and_uses_local_timeouts(
    monkeypatch: Any,
) -> None:
    import psycopg_pool

    from octop.infra.db.pool import PostgresPool

    monkeypatch.setattr(psycopg_pool, "ConnectionPool", _CapturedPool)
    pool = PostgresPool(
        "postgresql://app@pooler/octop",
        pooling_mode="transaction",
        session_conninfo="postgresql://app@direct/octop",
        statement_timeout_ms=1000,
        lock_timeout_ms=200,
        idle_in_transaction_timeout_ms=300,
    )
    captured: _CapturedPool = pool._pool  # type: ignore[assignment]
    assert captured.kwargs["kwargs"]["prepare_threshold"] is None
    assert captured.kwargs["configure"] is None

    conn = _ConfigConnection()
    pool._apply_transaction_timeouts(conn)
    assert conn.committed is False
    assert [(sql.split("(")[0], params) for sql, params in conn.calls] == [
        ("SELECT set_config", ("statement_timeout", "1000ms")),
        ("SELECT set_config", ("lock_timeout", "200ms")),
        ("SELECT set_config", ("idle_in_transaction_session_timeout", "300ms")),
    ]
    assert all("true" in sql for sql, _params in conn.calls)
    pool.close()


def test_postgres_pool_rejects_invalid_sizes(monkeypatch: Any) -> None:
    import psycopg_pool

    from octop.infra.db.pool import PostgresPool

    monkeypatch.setattr(psycopg_pool, "ConnectionPool", _CapturedPool)
    for kwargs in ({"min_size": 0, "max_size": 2}, {"min_size": 3, "max_size": 2}):
        try:
            PostgresPool("postgresql://app@db/octop", **kwargs)
        except ValueError as exc:
            assert "min_size" in str(exc)
        else:
            raise AssertionError("invalid pool size accepted")


def test_pg_runtime_connection_budget_formula() -> None:
    from octop.infra.db.pg_runtime import estimate_connection_budget

    budget = estimate_connection_budget(
        replicas=3,
        pool_max_size=8,
        listen_connections=1,
        session_lock_connections=4,
        raw_connections=2,
        migration_connections=1,
        admin_reserve=20,
    )
    assert budget["per_replica"] == 16
    assert budget["cluster"] == 48
    assert budget["recommended_max_connections"] == 68
