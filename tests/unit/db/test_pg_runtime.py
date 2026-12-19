"""PostgreSQL raw connection, session DSN, and runtime contract helpers."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from octop.config import DatabaseConfig
from octop.infra.db.pg_runtime import (
    apply_postgres_timeouts,
    assert_postgres_runtime_supported,
    connect_postgres,
    connect_timeout_for,
    session_conninfo_for,
)
from octop.infra.errors import ErrorCode, OctopError


class _FakeConn:
    def __init__(self) -> None:
        self.autocommit = False
        self.calls: list[tuple[str, Any]] = []
        self.committed = False
        self.closed = False

    def execute(self, sql: str, params: Any = None) -> None:
        self.calls.append((sql, params))

    def commit(self) -> None:
        self.committed = True

    def close(self) -> None:
        self.closed = True


def test_connect_postgres_uses_direct_session_dsn_and_connect_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import psycopg

    captured: dict[str, Any] = {}
    fake = _FakeConn()

    def fake_connect(conninfo: str, **kwargs: Any) -> _FakeConn:
        captured["conninfo"] = conninfo
        captured["kwargs"] = kwargs
        return fake

    monkeypatch.setattr(psycopg, "connect", fake_connect)
    target = SimpleNamespace(
        conninfo="postgresql://app@pooler/octop",
        session_conninfo="postgresql://app@direct/octop",
        connect_timeout_seconds=7,
        statement_timeout_ms=0,
        lock_timeout_ms=0,
        idle_in_transaction_timeout_ms=0,
    )
    conn = connect_postgres(target, autocommit=True, apply_timeouts=False)
    assert conn is fake
    assert captured == {
        "conninfo": "postgresql://app@direct/octop",
        "kwargs": {"autocommit": True, "connect_timeout": 7},
    }


def test_session_conninfo_for_prefers_database_method() -> None:
    database = DatabaseConfig(
        driver="postgresql",
        host="pooler.example",
        database="octop",
        user="octop",
        url="postgresql://u:p@pooler.example:6432/octop",
        direct_url="postgresql://u:p@db.example:5432/octop",
    )
    assert session_conninfo_for(database) == "postgresql://u:p@db.example:5432/octop"
    assert connect_timeout_for(database) == 5
    assert connect_timeout_for(SimpleNamespace()) is None


def test_connect_postgres_applies_raw_session_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import psycopg

    fake = _FakeConn()

    def fake_connect(conninfo: str, **kwargs: Any) -> _FakeConn:
        assert conninfo == "postgresql://u:p@db:5432/octop"
        assert kwargs["autocommit"] is False
        return fake

    monkeypatch.setattr(psycopg, "connect", fake_connect)
    database = DatabaseConfig(
        driver="postgresql",
        host="db",
        database="octop",
        user="u",
        password="p",
        statement_timeout_ms=1200,
        lock_timeout_ms=300,
        idle_in_transaction_timeout_ms=400,
    )
    conn = connect_postgres(database)
    assert conn is fake
    assert fake.committed is True
    assert [params for _sql, params in fake.calls] == [
        ("statement_timeout", "1200ms"),
        ("lock_timeout", "300ms"),
        ("idle_in_transaction_session_timeout", "400ms"),
    ]


def test_apply_postgres_timeouts_local_does_not_commit() -> None:
    fake = _FakeConn()
    apply_postgres_timeouts(
        fake,
        statement_timeout_ms=500,
        lock_timeout_ms=100,
        local=True,
    )
    assert fake.committed is False
    assert all("true" in sql for sql, _params in fake.calls)


def test_assert_postgres_runtime_supported_rejects_transaction_without_direct() -> None:
    bad = DatabaseConfig(
        driver="postgresql",
        host="pooler.example",
        database="octop",
        user="octop",
        pooling_mode="transaction",
    )
    with pytest.raises(OctopError) as exc:
        assert_postgres_runtime_supported(bad)
    assert exc.value.code is ErrorCode.INTERNAL_ERROR
    assert "direct_url" in exc.value.message

    good = DatabaseConfig(
        driver="postgresql",
        host="db.example",
        database="octop",
        user="octop",
        pooling_mode="transaction",
        direct_url="postgresql://octop@db.example:5432/octop",
    )
    assert_postgres_runtime_supported(good)
    assert_postgres_runtime_supported(DatabaseConfig())


def test_migration_timeout_settings_and_local_apply(monkeypatch) -> None:
    from octop.infra.db.pg_runtime import (
        apply_migration_lock_timeout,
        apply_migration_transaction_timeouts,
        migration_timeouts_ms,
    )

    calls: list[tuple[str, object]] = []

    class _Conn:
        def execute(self, sql: str, params: object = None) -> None:
            calls.append((sql, params))

    monkeypatch.delenv("OCTOP_MIGRATION_LOCK_TIMEOUT_MS", raising=False)
    monkeypatch.delenv("OCTOP_MIGRATION_STATEMENT_TIMEOUT_MS", raising=False)
    assert migration_timeouts_ms() == (30_000, 240_000)
    assert apply_migration_lock_timeout(_Conn()) == 30_000
    apply_migration_transaction_timeouts(_Conn())
    assert calls[0] == ("SELECT set_config(%s, %s, false)", ("lock_timeout", "30000ms"))
    assert calls[1] == ("SELECT set_config(%s, %s, true)", ("lock_timeout", "30000ms"))
    assert calls[2] == (
        "SELECT set_config(%s, %s, true)",
        ("statement_timeout", "240000ms"),
    )

    monkeypatch.setenv("OCTOP_MIGRATION_LOCK_TIMEOUT_MS", "0")
    monkeypatch.setenv("OCTOP_MIGRATION_STATEMENT_TIMEOUT_MS", "0")
    calls.clear()
    assert migration_timeouts_ms() == (0, 0)
    apply_migration_lock_timeout(_Conn())
    apply_migration_transaction_timeouts(_Conn())
    assert calls == []


def test_raw_connection_count_tracks_connect_and_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import psycopg

    from octop.infra.db.pg_runtime import raw_connection_count

    fake = _FakeConn()
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: fake)
    database = DatabaseConfig(
        driver="postgresql",
        host="db",
        database="octop",
        user="u",
        password="p",
    )
    before = raw_connection_count()
    conn = connect_postgres(database, apply_timeouts=False)
    assert raw_connection_count() == before + 1
    conn.close()
    assert raw_connection_count() == before
