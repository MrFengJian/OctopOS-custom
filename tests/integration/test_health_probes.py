"""Health probes: liveness/readiness split and authentication exemptions."""

from __future__ import annotations

from pathlib import Path

import pytest

from octop.infra.db import migrate, octopos_migrations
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


async def test_ready_503_when_core_schema_is_behind(
    tmp_octop_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with octop_client(tmp_octop_home) as (client, _srv):
        monkeypatch.setattr(migrate, "current_core_schema_version", lambda db: 0)
        ready = await client.get("/api/health/ready")
        assert ready.status_code == 503
        assert ready.json() == {"ok": False, "reason": "schema_mismatch"}


async def test_ready_200_when_schema_is_ahead_during_rolling_upgrade(
    tmp_octop_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Old replicas keep serving after a newer replica has run additive migrations."""
    async with octop_client(tmp_octop_home) as (client, srv):
        assert srv.services is not None
        dialect = srv.services.db.dialect
        monkeypatch.setattr(
            octopos_migrations,
            "current_version",
            lambda db: octopos_migrations.max_discovered_version(db.dialect) + 1,
        )
        monkeypatch.setattr(
            migrate,
            "current_core_schema_version",
            lambda db: migrate.max_core_schema_version(dialect) + 1,
        )
        ready = await client.get("/api/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {"ok": True}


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


class _FakeHAChecker:
    def __init__(self, report: object) -> None:
        self.report = report
        self.calls: list[bool] = []

    def validate(self, *, probe: bool = False) -> object:
        self.calls.append(probe)
        return self.report


async def test_ready_503_when_ha_workspace_backend_is_unreachable(
    tmp_octop_home: Path,
) -> None:
    from octop.infra.ha import HAConfigIssue, HAConfigReport

    async with octop_client(tmp_octop_home) as (client, srv):
        checker = _FakeHAChecker(
            HAConfigReport(
                fatal=(
                    HAConfigIssue(
                        "workspace_backend_unreachable",
                        "workspace backend postgres for agent a1 is unreachable: timed out",
                    ),
                )
            )
        )
        srv.ha_checker = checker  # type: ignore[assignment]
        ready = await client.get("/api/health/ready")
        assert ready.status_code == 503
        body = ready.json()
        assert body["ok"] is False
        assert body["reason"] == "workspace_backend_unreachable"
        assert "agent a1" in body["detail"]
        assert checker.calls == [True]


async def test_ready_503_when_ha_strict_workspace_is_not_migratable(
    tmp_octop_home: Path,
) -> None:
    from octop.infra.ha import HAConfigIssue, HAConfigReport

    async with octop_client(tmp_octop_home) as (client, srv):
        srv.ha_checker = _FakeHAChecker(  # type: ignore[assignment]
            HAConfigReport(
                fatal=(
                    HAConfigIssue(
                        "workspace_backend_not_migratable",
                        "agent a1 (bot): backend.local_shell is node-local",
                    ),
                )
            )
        )
        ready = await client.get("/api/health/ready")
        assert ready.status_code == 503
        assert ready.json()["reason"] == "workspace_backend_not_migratable"
        assert "local_shell" in ready.json()["detail"]


async def test_ready_200_with_warnings_in_ha_warn_mode(tmp_octop_home: Path) -> None:
    from octop.infra.ha import HAConfigReport

    async with octop_client(tmp_octop_home) as (client, srv):
        srv.ha_checker = _FakeHAChecker(  # type: ignore[assignment]
            HAConfigReport(warnings=("agent a1 (bot): local_shell is node-local",))
        )
        ready = await client.get("/api/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {
            "ok": True,
            "warnings": ["agent a1 (bot): local_shell is node-local"],
        }


async def test_ready_200_with_clean_ha_check(tmp_octop_home: Path) -> None:
    from octop.infra.ha import HAConfigReport

    async with octop_client(tmp_octop_home) as (client, srv):
        srv.ha_checker = _FakeHAChecker(HAConfigReport())  # type: ignore[assignment]
        ready = await client.get("/api/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {"ok": True}


async def test_http_requests_echo_or_generate_trace_id(tmp_octop_home: Path) -> None:
    async with octop_client(tmp_octop_home) as (client, _srv):
        provided = await client.get(
            "/api/health/live",
            headers={"X-Octop-Trace-Id": "tr_provided"},
        )
        assert provided.status_code == 200
        assert provided.headers["x-octop-trace-id"] == "tr_provided"

        generated = await client.get("/api/health/live")
        assert generated.status_code == 200
        assert generated.headers["x-octop-trace-id"].startswith("tr_")
