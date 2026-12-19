"""Choose knowledge file and vector storage from the control-plane driver."""

from __future__ import annotations

from typing import Any, cast

from octop.config import DatabaseConfig
from octop.infra.knowledge.index import KnowledgeIndex
from octop.infra.knowledge.pg_index import PgVectorKnowledgeIndex


def postgres_database(source: Any) -> DatabaseConfig | None:
    """Return the PostgreSQL config when *source* is a PG control plane.

    *source* may be an ``OctopConfig``, a services object, or a server.
    SQLite (and missing config) returns ``None`` so callers keep local files.
    """
    config = getattr(source, "config", None)
    if config is None:
        services = getattr(source, "services", None)
        config = getattr(services, "config", None) if services is not None else None
    if config is None:
        config = getattr(source, "_config", None)
    database = getattr(config, "database", None) if config is not None else None
    if database is None and getattr(source, "is_postgresql", False):
        database = source
    if database is None or not getattr(database, "is_postgresql", False):
        return None
    return cast(DatabaseConfig, database)


def postgres_pool(source: Any) -> Any | None:
    """Return the shared PostgreSQL pool when *source* exposes one."""
    db = getattr(source, "db", None)
    if db is None:
        services = getattr(source, "services", None)
        if services is not None:
            db = getattr(services, "db", None)
    if db is None:
        repos = getattr(source, "repos", None)
        if repos is not None:
            db = getattr(repos, "db", None)
    if db is None and getattr(source, "dialect", None) == "postgresql":
        db = source
    if db is not None and getattr(db, "dialect", None) == "postgresql":
        return db
    return None


def open_knowledge_index(services: Any, kb_id: str) -> KnowledgeIndex | PgVectorKnowledgeIndex:
    """SQLite sidecar index, or pgvector when the control plane is PostgreSQL."""
    database = postgres_database(services)
    if database is None:
        return KnowledgeIndex(kb_id)
    return PgVectorKnowledgeIndex(kb_id, database, db=postgres_pool(services))
