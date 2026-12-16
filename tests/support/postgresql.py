"""Helpers for gated live-PostgreSQL tests.

Prefer a throwaway schema per test so parallel xdist workers and repeated runs
do not share ``public`` state::

    export OCTOP_TEST_DATABASE_URL='postgresql://postgres:postgres@127.0.0.1:15432/octop_test'

    with postgres_test_schema("light_app") as url:
        pool = PostgresPool(url)  # search_path=<schema>,public

For tests that reset schema state themselves, ``url_with_search_path`` can point
an existing URL (or a copied env value) at a dedicated schema.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import pytest

requires_postgresql = pytest.mark.skipif(
    not os.environ.get("OCTOP_TEST_DATABASE_URL"),
    reason="set OCTOP_TEST_DATABASE_URL to run PostgreSQL tests",
)


def database_url() -> str:
    """The base test database URL from the environment."""
    return os.environ["OCTOP_TEST_DATABASE_URL"]


def url_with_search_path(url: str, schema: str) -> str:
    """Return *url* with libpq ``options=-c search_path=<schema>,public``."""
    parsed = urlsplit(url)
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key != "options"
    ]
    query.append(("options", f"-c search_path={schema},public"))
    return urlunsplit(parsed._replace(query=urlencode(query, quote_via=quote)))


@contextmanager
def postgres_test_schema(prefix: str = "octop_test") -> Iterator[str]:
    """Create an empty throwaway schema and yield a URL pointed at it.

    The schema is dropped afterwards. ``public`` stays on the search path so a
    PostgreSQL instance-level ``vector`` extension remains reachable.
    """
    import psycopg

    base = database_url()
    schema = f"{prefix}_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
    try:
        yield url_with_search_path(base, schema)
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
