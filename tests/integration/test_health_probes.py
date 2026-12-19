"""Health probes: liveness/readiness split and authentication exemptions."""

from __future__ import annotations

from pathlib import Path

import pytest

from octop.infra.db import octopos_migrations
from tests.support.app import octop_client


async def test_live_and_ready_are_unauthenticated_and_ready_on_running_server(
    tmp_octop_home: Path,
) -> None:
    async with octop_client(tmp_octop_home) as (client, _srv):
        live = await client.get("/api/health/live")
        assert live.status_code == 200
        assert live.json() == {"ok": True}
        ready = await client.get("/api/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {"ok": True}


async def test_ready_503_when_database_deferred(tmp_octop_home: Path) -> None:
    async with octop_client(tmp_octop_home, bind_database=False) as (client, _srv):
        live = await client.get("/api/health/live")
        assert live.status_code == 200
        ready = await client.get("/api/health/ready")
        assert ready.status_code == 503
        assert ready.json() == {"ok": False, "reason": "database_not_bound"}


async def test_ready_503_when_schema_mismatches(
    tmp_octop_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with octop_client(tmp_octop_home) as (client, _srv):
        monkeypatch.setattr(octopos_migrations, "current_version", lambda db: 1)
        ready = await client.get("/api/health/ready")
        assert ready.status_code == 503
        assert ready.json() == {"ok": False, "reason": "schema_mismatch"}


async def test_ready_503_when_database_ping_fails(
    tmp_octop_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with octop_client(tmp_octop_home) as (client, srv):
        assert srv.services is not None

        def boom():
            raise RuntimeError("database down")

        monkeypatch.setattr(srv.services.db, "connect", boom)
        ready = await client.get("/api/health/ready")
        assert ready.status_code == 503
        assert ready.json() == {"ok": False, "reason": "database_unreachable"}
