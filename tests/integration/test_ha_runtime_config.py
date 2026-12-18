"""Two-replica runtime configuration convergence (WP1.0)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from octop.config import OctopConfig
from octop.infra.agents.manager import AgentCreateSpec, AgentManager
from octop.infra.agents.runtime_sync import RuntimeConfigReconciler
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.services import build_shared_services
from octop.infra.utils.paths import PathLayout
from tests.support.harness import build_harness_manager_mock


class _Replica:
    def __init__(self, services: Any, instance_id: str) -> None:
        self.manager = AgentManager(
            repos=services.repos,
            paths=services.paths,
            instance_id=instance_id,
            config=services.config,
        )
        self.harness = build_harness_manager_mock()
        for provider in self.manager.providers.build_harness_configs():
            self.harness.add_provider(provider)
        self.manager._harness_manager = self.harness
        self.reconciler = RuntimeConfigReconciler(
            manager=self.manager,
            db=services.db,
            plugin_manager=None,
        )


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, _Replica, _Replica]:
    monkeypatch.setenv("OCTOP_HA", "1")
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
    replica_a = _Replica(services, "replica-a")
    replica_b = _Replica(services, "replica-b")
    return services, replica_a, replica_b


@pytest.mark.asyncio
async def test_agent_create_update_stop_delete_converges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _services, a, b = _setup(tmp_path, monkeypatch)
    await b.reconciler.prime()

    created = await a.manager.create(AgentCreateSpec(name="converge-bot"))
    result = await b.reconciler.reconcile_once()
    assert "agents" in result.changed
    assert b.manager._octop_harness_or_none(created.agent_id) is not None
    b.manager.get_agent(created.agent_id)

    await a.manager.update(created.agent_id, description="updated config")
    await b.reconciler.reconcile_once()
    assert b.harness.arebuild_agent.await_count >= 1

    await a.manager.stop(created.agent_id)
    await b.reconciler.reconcile_once()
    assert b.manager._octop_harness_or_none(created.agent_id) is None
    row = b.manager.get_row(created.agent_id)
    assert row is not None and row.last_state == "stopped"

    await a.manager.start(created.agent_id)
    await b.reconciler.reconcile_once()
    assert b.manager._octop_harness_or_none(created.agent_id) is not None

    await a.manager.delete(created.agent_id)
    await b.reconciler.reconcile_once()
    assert b.manager._octop_harness_or_none(created.agent_id) is None
    assert b.manager.get_row(created.agent_id) is None


@pytest.mark.asyncio
async def test_agent_create_converges_without_waiting_for_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _services, a, b = _setup(tmp_path, monkeypatch)
    created = await a.manager.create(AgentCreateSpec(name="lazy-bot"))
    assert b.manager._octop_harness_or_none(created.agent_id) is None

    await b.manager.ensure_agent_running(created.agent_id)
    assert b.manager._octop_harness_or_none(created.agent_id) is not None


@pytest.mark.asyncio
async def test_provider_security_tool_guard_and_connectors_converge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    services, a, b = _setup(tmp_path, monkeypatch)
    await b.reconciler.prime()

    services.provider_repo.create(
        name="new-provider",
        kind="openai",
        base_url="https://new.example.com/v1",
        api_key="sk-new",
        models_json=json.dumps([{"id": "m1", "enabled": True}]),
    )
    result = await b.reconciler.reconcile_once()
    assert "providers" in result.changed
    assert any(p.id == "new-provider" for p in b.harness._providers)

    services.repos.settings_repo.set(
        "security_policy",
        json.dumps({"hitl": {"enabled": True}, "tool_guard": {"enabled": True}}),
    )
    result = await b.reconciler.reconcile_once()
    assert "security" in result.changed
    b.harness.set_security_policy.assert_called()

    services.repos.settings_repo.set(
        "tool_guard.dangerous_shell_commands",
        "- id: TEST_RULE\n  tools: [bash]\n  params: [command]\n"
        "  category: sensitive_file_access\n  severity: MEDIUM\n"
        "  patterns: ['rm -rf']\n  description: test\n",
    )
    result = await b.reconciler.reconcile_once()
    assert "tool_guard" in result.changed
    assert "TEST_RULE" in b.manager._tool_guard_rules.rules_file.read_text(encoding="utf-8")

    services.repos.settings_repo.set(
        "memory_global_defaults",
        json.dumps({"aux_model": "test-openai/gpt-4o-mini"}),
    )
    result = await b.reconciler.reconcile_once()
    assert "memory_defaults" in result.changed

    user_id = services.repos.user_repo.create(
        username="conn-user", password_hash="h", role="member"
    )
    services.repos.connector_repo.create(
        instance_id="conn-1",
        user_id=user_id,
        kind="custom-mcp",
        display_name="Custom",
        mcp_server_name="custom",
        config_json=json.dumps({"url": "https://mcp.example.com"}),
    )
    b.manager.reload_connectors_for_user = AsyncMock()  # type: ignore[method-assign]
    result = await b.reconciler.reconcile_once()
    assert "connectors" in result.changed
    b.manager.reload_connectors_for_user.assert_awaited_once_with(user_id)


@pytest.mark.asyncio
async def test_plugin_revision_converges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    services, a, b = _setup(tmp_path, monkeypatch)
    plugin_manager = SimpleNamespace(
        load_installed=MagicMock(),
    )
    refresh_channels = AsyncMock()
    reconciler = RuntimeConfigReconciler(
        manager=b.manager,
        db=services.db,
        plugin_manager=plugin_manager,
        refresh_plugin_channels=refresh_channels,
    )
    await reconciler.prime()

    services.repos.settings_repo.set("plugins.revision", "1")
    services.repos.settings_repo.set("plugins.enabled", json.dumps({"demo": True}))
    result = await reconciler.reconcile_once()
    assert "plugins" in result.changed
    plugin_manager.load_installed.assert_called_once_with(install_deps=True)
    refresh_channels.assert_awaited_once()


@pytest.mark.asyncio
async def test_runtime_state_writes_do_not_trigger_reconcile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    services, a, b = _setup(tmp_path, monkeypatch)
    created = await a.manager.create(AgentCreateSpec(name="state-only"))
    await b.reconciler.prime()
    repo = services.repos.agent_repo
    repo.set_instance_state(created.agent_id, "replica-x", "failed", error="boom")
    repo.set_state(created.agent_id, "failed", error="boom")

    result = await b.reconciler.reconcile_once()
    assert result.changed == ()
