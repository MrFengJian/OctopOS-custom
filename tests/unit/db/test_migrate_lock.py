"""Core migration advisory lock wrapper."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import psycopg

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
    assert calls[1][0].startswith("SELECT pg_advisory_lock")
    assert calls[2] == "body"
    assert calls[3][0].startswith("SELECT pg_advisory_unlock")


def test_postgres_migration_lock_skips_sqlite(monkeypatch: Any) -> None:
    def fail_connect(*args: Any, **kwargs: Any):
        raise AssertionError("SQLite must not open a lock connection")

    monkeypatch.setattr(psycopg, "connect", fail_connect)
    db = SimpleNamespace(dialect="sqlite", conninfo="")

    with migrate._postgres_migration_lock(db):
        ran = True
    assert ran
