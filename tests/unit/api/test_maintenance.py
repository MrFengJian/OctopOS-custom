"""Maintenance (drain) mode: readiness 503 and new-turn rejection."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from octop.api.routers.health import health_ready
from octop.infra.server import OctopServer


@pytest.mark.asyncio
async def test_draining_replica_reports_not_ready(tmp_path: Path) -> None:
    server = OctopServer(home=tmp_path / ".octop")
    server._started = True
    server.set_draining(True, reason="upgrade drain")
    request: Any = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(octop_server=server)))

    response = await health_ready(request)

    assert response.status_code == 503
    body = response.body.decode("utf-8")
    assert '"reason":"draining"' in body
    assert "upgrade drain" in body
    server.set_draining(False)
    assert server.is_draining is False


@pytest.mark.asyncio
async def test_maintenance_marker_file_reports_not_ready(tmp_path: Path) -> None:
    server = OctopServer(home=tmp_path / ".octop")
    server.paths.root.mkdir(parents=True, exist_ok=True)
    (server.paths.root / ".maintenance").write_text("drain", encoding="utf-8")
    server._started = True
    request: Any = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(octop_server=server)))

    response = await health_ready(request)

    assert response.status_code == 503
    body = response.body.decode("utf-8")
    assert '"reason":"draining"' in body
    assert "maintenance marker file present" in body
    assert server.is_draining is True
    server.set_draining(False)
    assert server.is_draining is False
