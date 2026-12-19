"""Non-turn workspace write leases share agent_turn:{agent_id} with HA turns."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from tests.support.fakes import FakeHarnessAgent

from octop.config import OctopConfig
from octop.infra.agents.manager import AgentManager
from octop.infra.agents.workspace.write_lease import (
    AgentWorkspaceBusy,
    agent_workspace_write_lease,
    agent_workspace_write_lease_sync,
)
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.ha_state import HaStateRepo
from octop.infra.db.services import build_shared_services
from octop.infra.errors import ErrorCode
from octop.infra.gateway.thread_turn_lease import agent_turn_key
from octop.infra.utils.paths import PathLayout


@pytest.fixture
def pool(tmp_path: Path) -> SqlitePool:
    db = SqlitePool(tmp_path / "octop.db")
    run_migrations(db)
    return db


@pytest.mark.asyncio
async def test_write_lease_excludes_other_replicas_and_is_reentrant(
    pool: SqlitePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    async with agent_workspace_write_lease("agent-1", db=pool, instance_id="replica-a") as lease:
        assert lease is not None and lease.held
        with pytest.raises(AgentWorkspaceBusy) as exc:
            async with agent_workspace_write_lease("agent-1", db=pool, instance_id="replica-b"):
                pass
        assert exc.value.code is ErrorCode.AGENT_BUSY
        # Same task + replica may nest (startup -> skill sync -> seeding).
        async with agent_workspace_write_lease(
            "agent-1", db=pool, instance_id="replica-a"
        ) as nested:
            assert nested is lease
        # Another agent is independent.
        async with agent_workspace_write_lease(
            "agent-2", db=pool, instance_id="replica-b"
        ) as other:
            assert other is not None and other.held
    async with agent_workspace_write_lease(
        "agent-1", db=pool, instance_id="replica-b"
    ) as next_owner:
        assert next_owner is not None


def test_sync_write_lease_rejects_busy_and_releases(
    pool: SqlitePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    with agent_workspace_write_lease_sync("agent-sync", db=pool, instance_id="replica-a"):
        try:
            with agent_workspace_write_lease_sync("agent-sync", db=pool, instance_id="replica-b"):
                pass
        except AgentWorkspaceBusy:
            pass
        else:
            pytest.fail("sync lease should reject another replica")
    with agent_workspace_write_lease_sync("agent-sync", db=pool, instance_id="replica-b"):
        pass


@pytest.mark.asyncio
async def test_write_lease_waits_then_acquires_after_release(
    pool: SqlitePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    holder_ready = asyncio.Event()
    release_holder = asyncio.Event()

    async def holder() -> None:
        async with agent_workspace_write_lease("agent-w", db=pool, instance_id="replica-a"):
            holder_ready.set()
            await release_holder.wait()

    task = asyncio.create_task(holder())
    await holder_ready.wait()
    waiter = asyncio.create_task(_acquire_and_release(pool))
    await asyncio.sleep(0.15)
    assert not waiter.done()
    release_holder.set()
    await task
    await asyncio.wait_for(waiter, timeout=3.0)


async def _acquire_and_release(pool: SqlitePool) -> None:
    async with agent_workspace_write_lease(
        "agent-w",
        db=pool,
        instance_id="replica-b",
        wait_seconds=3.0,
        poll_seconds=0.02,
    ) as lease:
        assert lease is not None and lease.held


@pytest.mark.asyncio
async def test_start_agent_skips_workspace_seeding_while_turn_owns_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from octop_harness.plugins.registry import PluginRegistry

    monkeypatch.setattr(PluginRegistry, "_instance", None)
    paths = PathLayout(tmp_path / ".octop")
    paths.ensure_root()
    db = SqlitePool(paths.db)
    run_migrations(db)
    services = build_shared_services(db=db, paths=paths, config=OctopConfig())
    manager = AgentManager(repos=services.repos, paths=services.paths)
    monkeypatch.setenv("OCTOP_HA", "1")

    fake_agent = FakeHarnessAgent()
    fake_hm = MagicMock()
    fake_hm.shared_factory = object()
    fake_hm.get_agent.side_effect = KeyError("missing")
    fake_hm.acreate_agent = AsyncMock(return_value=MagicMock(agent=fake_agent))
    manager._harness_manager = fake_hm
    manager._repos.agent_repo.create(
        agent_id="BUSY01",
        user_id=None,
        name="busy",
        config_json=json.dumps({"memory": {"memory_enabled": False}}),
    )
    row = manager._repos.agent_repo.get("BUSY01")
    assert row is not None
    post_start = AsyncMock()
    monkeypatch.setattr(manager, "_post_start_agent", post_start)
    repo = HaStateRepo(db)
    key = agent_turn_key("BUSY01")
    assert repo.claim_job(key, "other-replica:token", lease_seconds=90) is True
    try:
        agent = await manager._start_agent(row, init_workspace=True)
    finally:
        repo.release_job(key, "other-replica:token")
    assert agent is fake_agent
    assert fake_hm.acreate_agent.await_args.kwargs["init_workspace"] is False
    assert post_start.await_args.kwargs["sync_workspace"] is False


def test_team_manifest_write_uses_workspace_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from octop.infra.agents.teams.service import TeamService

    monkeypatch.setattr("octop_harness.plugins.registry.PluginRegistry._instance", None)
    paths = PathLayout(tmp_path / ".octop")
    paths.ensure_root()
    db = SqlitePool(paths.db)
    run_migrations(db)
    services = build_shared_services(db=db, paths=paths, config=OctopConfig())
    monkeypatch.setenv("OCTOP_HA", "1")

    class _Workspace:
        def __init__(self) -> None:
            self.files: dict[str, str] = {}

        def read_text(self, path: str) -> str | None:
            return self.files.get(path)

        def write_text(self, path: str, content: str, force: bool = False) -> None:
            del force
            self.files[path] = content

    workspace = _Workspace()
    teams = TeamService(services.repos, workspace_for=lambda _agent_id: workspace)
    repo = HaStateRepo(db)
    key = agent_turn_key("team-1")
    assert repo.claim_job(key, "other-replica:token", lease_seconds=90) is True
    try:
        with pytest.raises(AgentWorkspaceBusy):
            teams.replace_members("team-1", ["member-1"])
    finally:
        repo.release_job(key, "other-replica:token")
    teams.replace_members("team-1", ["member-1"])
    assert '"members": [\n    "member-1"\n  ]' in workspace.files[".octop/manifest.json"]
