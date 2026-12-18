"""Per-replica agent runtime state and shared desired state (WP1.0)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from tests.support.harness import build_harness_manager_mock

from octop.config import OctopConfig
from octop.infra.agents.manager import AgentCreateSpec, AgentManager
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.services import build_shared_services
from octop.infra.utils.paths import PathLayout


def _services(tmp_path: Path) -> Any:
    db = SqlitePool(tmp_path / "octop.db")
    run_migrations(db)
    services = build_shared_services(db=db, paths=PathLayout(tmp_path), config=OctopConfig())
    services.provider_repo.create(
        name="test-openai",
        kind="openai",
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        models_json=json.dumps(
            [{"id": "gpt-4o-mini", "name": "gpt-4o-mini", "enabled": True}],
        ),
    )
    return services


def _manager(services: Any, instance_id: str) -> AgentManager:
    manager = AgentManager(
        repos=services.repos,
        paths=services.paths,
        instance_id=instance_id,
    )
    fake_hm = build_harness_manager_mock()
    for provider in manager.providers.build_harness_configs():
        fake_hm.add_provider(provider)
    manager._harness_manager = fake_hm
    return manager


def test_desired_state_and_instance_state_round_trip(tmp_path: Path) -> None:
    services = _services(tmp_path)
    repo = services.repos.agent_repo
    repo.create(agent_id="a1", user_id=None, name="bot")

    row = repo.get("a1")
    assert row is not None
    assert row.desired_state == "running"

    repo.set_desired_state("a1", "stopped")
    stopped = repo.get("a1")
    assert stopped is not None and stopped.desired_state == "stopped"

    repo.set_instance_state("a1", "inst-a", "running")
    repo.set_instance_state("a1", "inst-b", "failed", error="boom")
    states_b = repo.list_instance_states("inst-b")
    assert states_b["a1"].state == "failed"
    assert states_b["a1"].last_error == "boom"
    assert repo.get_instance_state("a1", "inst-a").state == "running"  # type: ignore[union-attr]

    repo.clear_instance_state("a1", "inst-a")
    assert repo.get_instance_state("a1", "inst-a") is None
    assert "a1" in repo.list_instance_states("inst-b")

    repo.delete("a1")
    assert repo.list_instance_states("inst-b") == {}


@pytest.mark.asyncio
async def test_ha_state_writes_are_isolated_from_shared_last_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    services = _services(tmp_path)
    manager = _manager(services, "inst-a")
    repo = services.repos.agent_repo

    row = await manager.create(AgentCreateSpec(name="ha-bot"))
    raw = repo.get(row.agent_id)
    assert raw is not None
    assert raw.last_state is None
    assert raw.desired_state == "running"
    local = repo.get_instance_state(row.agent_id, "inst-a")
    assert local is not None and local.state == "running"
    assert manager.get_row(row.agent_id).last_state == "running"  # type: ignore[union-attr]

    await manager.stop(row.agent_id)
    raw = repo.get(row.agent_id)
    assert raw is not None
    assert raw.last_state is None
    assert raw.desired_state == "stopped"
    local = repo.get_instance_state(row.agent_id, "inst-a")
    assert local is not None and local.state == "stopped"
    assert manager.get_row(row.agent_id).last_state == "stopped"  # type: ignore[union-attr]

    await manager.start(row.agent_id)
    raw = repo.get(row.agent_id)
    assert raw is not None
    assert raw.desired_state == "running"
    local = repo.get_instance_state(row.agent_id, "inst-a")
    assert local is not None and local.state == "running"


@pytest.mark.asyncio
async def test_ensure_agent_running_starts_desired_enabled_agent_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    services = _services(tmp_path)
    manager = _manager(services, "inst-b")
    repo = services.repos.agent_repo
    repo.create(agent_id="lazy1", user_id=None, name="lazy")

    await manager.ensure_agent_running("lazy1")
    assert manager._octop_harness_or_none("lazy1") is not None

    repo.set_desired_state("lazy1", "stopped")
    repo.create(agent_id="lazy2", user_id=None, name="stopped")
    repo.set_desired_state("lazy2", "stopped")
    await manager.ensure_agent_running("lazy2")
    assert manager._octop_harness_or_none("lazy2") is None
