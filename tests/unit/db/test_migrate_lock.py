"""Core migration advisory lock wrapper."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest

from octop.infra.db import migrate


class _FakeLockConn:
    def __init__(self, calls: list[Any]) -> None:
        self.calls = calls

    def __enter__(self) -> _FakeLockConn:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def execute(self, sql: str, params: object = None) -> None:
        self.calls.append((sql, params))


def test_postgres_migration_lock_acquires_and_releases(monkeypatch: Any) -> None:
    calls: list[Any] = []

    @contextmanager
    def fake_connect(conninfo: str, **kwargs: Any):
        calls.append(("connect", conninfo, kwargs))
        yield _FakeLockConn(calls)

    monkeypatch.setattr(psycopg, "connect", fake_connect)
    db = SimpleNamespace(dialect="postgresql", conninfo="postgresql://octop/db")

    with migrate._postgres_migration_lock(db):
        calls.append("body")

    assert calls[0] == ("connect", "postgresql://octop/db", {"autocommit": True})
    assert calls[1] == (
        "SELECT set_config(%s, %s, false)",
        ("lock_timeout", "30000ms"),
    )
    assert calls[2][0].startswith("SELECT pg_advisory_lock")
    assert calls[3] == "body"
    assert calls[4][0].startswith("SELECT pg_advisory_unlock")


def test_postgres_migration_lock_skips_sqlite(monkeypatch: Any) -> None:
    def fail_connect(*args: Any, **kwargs: Any):
        raise AssertionError("SQLite must not open a lock connection")

    monkeypatch.setattr(psycopg, "connect", fail_connect)
    db = SimpleNamespace(dialect="sqlite", conninfo="")

    with migrate._postgres_migration_lock(db):
        ran = True
    assert ran


def test_postgres_migration_lock_timeout_is_configurable(monkeypatch: Any) -> None:
    calls: list[Any] = []

    @contextmanager
    def fake_connect(conninfo: str, **kwargs: Any):
        calls.append(("connect", conninfo, kwargs))
        yield _FakeLockConn(calls)

    monkeypatch.setenv("OCTOP_MIGRATION_LOCK_TIMEOUT_MS", "12345")
    monkeypatch.setenv("OCTOP_MIGRATION_STATEMENT_TIMEOUT_MS", "67890")
    monkeypatch.setattr(psycopg, "connect", fake_connect)
    db = SimpleNamespace(dialect="postgresql", conninfo="postgresql://octop/db")

    with migrate._postgres_migration_lock(db):
        pass

    assert calls[1] == ("SELECT set_config(%s, %s, false)", ("lock_timeout", "12345ms"))
    from octop.infra.db.pg_runtime import migration_timeouts_ms

    assert migration_timeouts_ms() == (12345, 67890)


def test_postgres_migration_lock_reports_timeout(monkeypatch: Any) -> None:
    class _TimeoutConn(_FakeLockConn):
        def execute(self, sql: str, params: object = None) -> None:
            if "pg_advisory_lock" in sql:
                exc = RuntimeError("canceling statement due to lock timeout")
                exc.sqlstate = "55P03"  # type: ignore[attr-defined]
                raise exc
            super().execute(sql, params)

    @contextmanager
    def fake_connect(conninfo: str, **kwargs: Any):
        yield _TimeoutConn([])

    monkeypatch.setenv("OCTOP_MIGRATION_LOCK_TIMEOUT_MS", "250")
    monkeypatch.setattr(psycopg, "connect", fake_connect)
    db = SimpleNamespace(dialect="postgresql", conninfo="postgresql://octop/db")

    with pytest.raises(RuntimeError) as exc, migrate._postgres_migration_lock(db):
        pass
    assert "250ms" in str(exc.value)
    assert "migration lock" in str(exc.value)
