"""Cross-process session locks for long MiniApp operations (PostgreSQL only).

Short write transactions use ``lock_light_app`` (transaction-scoped advisory
lock, see ``repos/_base.py``). Operations that span awaits/file IO (``run_source``)
cannot hold a transaction, so they take a session-level advisory lock on a
dedicated autocommit connection under a different key namespace
(``light_app_ops:`` vs ``light_app:``) so the inner repo transactions never
self-block on the outer session lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from octop.infra.errors import ErrorCode, OctopError

OPS_LOCK_TIMEOUT_SECONDS = 30.0
OPS_LOCK_POLL_SECONDS = 0.2


def _ops_lock_key(app_id: str, scope: str = "ops") -> str:
    return f"light_app_{scope}:{app_id}"


@asynccontextmanager
async def app_ops_lock(
    db: Any,
    app_id: str,
    *,
    scope: str = "ops",
    timeout_seconds: float = OPS_LOCK_TIMEOUT_SECONDS,
) -> AsyncIterator[None]:
    """Serialize long per-app operations across replicas; raises APP_BUSY on timeout."""
    if getattr(db, "dialect", "") != "postgresql":
        yield
        return
    conninfo = getattr(db, "conninfo", None)
    if not conninfo:
        raise OctopError(
            ErrorCode.INTERNAL_ERROR,
            "PostgreSQL session lock requires db.conninfo",
        )

    def acquire() -> Any:
        from octop.infra.db.pg_runtime import connect_postgres  # noqa: PLC0415

        conn = connect_postgres(db, autocommit=True, apply_timeouts=False)
        key = _ops_lock_key(app_id, scope)
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        try:
            while True:
                row = conn.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (key,)).fetchone()
                if row is not None and bool(row[0]):
                    return conn
                if time.monotonic() >= deadline:
                    raise OctopError(
                        ErrorCode.APP_BUSY,
                        "another operation is already running for this app; try again shortly",
                        details={"retry_after": 5},
                    )
                time.sleep(OPS_LOCK_POLL_SECONDS)
        except BaseException:
            with contextlib.suppress(Exception):
                conn.close()
            raise

    conn = await asyncio.to_thread(acquire)
    try:
        yield
    finally:

        def release() -> None:
            with contextlib.suppress(Exception):
                conn.execute(
                    "SELECT pg_advisory_unlock(hashtext(%s))",
                    (_ops_lock_key(app_id, scope),),
                )
            with contextlib.suppress(Exception):
                conn.close()

        await asyncio.to_thread(release)
