"""PostgreSQL content backend inherits database TLS and connect timeout settings."""

from __future__ import annotations

from octop.config import DatabaseConfig
from octop.infra.db import file_store


def test_open_postgres_files_honors_url_sslmode_and_connect_timeout(
    monkeypatch,
) -> None:
    monkeypatch.setattr(file_store, "adopt_legacy_content_tables", lambda *_a, **_k: None)
    database = DatabaseConfig(
        driver="postgresql",
        url="postgresql://u:p@db.example:5432/octop?sslmode=require&application_name=octop",
        connect_timeout_seconds=9,
    )
    backend = file_store.open_postgres_files(
        database, schema="public", table=file_store.KNOWLEDGE_FILES
    )
    assert backend._config.sslmode == "require"
    assert backend._config.connection_timeout == 9.0


def test_open_postgres_files_explicit_sslmode_overrides_url(monkeypatch) -> None:
    monkeypatch.setattr(file_store, "adopt_legacy_content_tables", lambda *_a, **_k: None)
    database = DatabaseConfig(
        driver="postgresql",
        url="postgresql://u:p@db.example:5432/octop?sslmode=prefer",
        sslmode="verify-full",
        connect_timeout_seconds=7,
    )
    backend = file_store.open_postgres_files(database, schema="public", table="knowledge_files")
    assert backend._config.sslmode == "verify-full"
    assert backend._config.connection_timeout == 7.0


def test_open_postgres_files_uses_direct_url_ssl_and_host(monkeypatch) -> None:
    monkeypatch.setattr(file_store, "adopt_legacy_content_tables", lambda *_a, **_k: None)
    database = DatabaseConfig(
        driver="postgresql",
        host="pooler.example",
        database="octop",
        user="u",
        url="postgresql://u:p@pooler.example:6432/octop",
        pooling_mode="transaction",
        direct_url="postgresql://u:p@db.example:5432/octop?sslmode=require",
    )
    backend = file_store.open_postgres_files(database, schema="public", table="knowledge_files")
    assert backend._config.host == "db.example"
    assert backend._config.sslmode == "require"
