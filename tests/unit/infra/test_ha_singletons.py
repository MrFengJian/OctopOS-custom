"""HA singleton helpers: system-job slot wrapper and claim-protected jobs."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from octop.infra.cron.manager import CronManager
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool


def test_system_job_wrapper_runs_once_per_slot(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    calls: list[int] = []

    async def job() -> None:
        calls.append(1)

    host_a = SimpleNamespace(_repos=SimpleNamespace(db=pool))
    host_b = SimpleNamespace(_repos=SimpleNamespace(db=pool))
    wrap_a = CronManager._wrap_system_job(host_a, "team_sweeper", 60, job)
    wrap_b = CronManager._wrap_system_job(host_b, "team_sweeper", 60, job)

    asyncio.run(wrap_a())
    asyncio.run(wrap_b())
    assert len(calls) == 1

    with pool.transaction() as conn:
        conn.execute("UPDATE system_job_runs SET next_due_at = 0 WHERE job_id = 'team_sweeper'")
    asyncio.run(wrap_b())
    assert len(calls) == 2


def test_proactive_reconcile_drops_disabled_and_schedules_enabled(tmp_path: Path) -> None:
    from octop.infra.db.repos.agents import AgentRepo
    from octop.infra.db.repos.proactive_care_config import (
        ProactiveCareConfig,
        ProactiveCareConfigRepo,
    )
    from octop.infra.db.repos.sessions import SessionRepo
    from octop.infra.db.repos.users import UserRepo
    from octop.infra.proactive.scheduler import ProactiveCareScheduler

    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    user_id = UserRepo(pool).create(username="alice", password_hash="h", role="admin")
    agents = AgentRepo(pool)
    agents.create(agent_id="agent-off", user_id=user_id, name="off")
    agents.create(agent_id="agent-on", user_id=user_id, name="on")
    config_repo = ProactiveCareConfigRepo(pool)
    config_repo.upsert(ProactiveCareConfig(agent_id="agent-off", enabled=False))
    scheduler = ProactiveCareScheduler(
        care_service=object(),
        config_repo=config_repo,
        session_repo=SessionRepo(pool),
        agent_repo=agents,
    )
    scheduled: list[str] = []
    scheduler.ensure_scheduled = lambda agent_id: scheduled.append(agent_id)  # type: ignore[method-assign]

    async def scenario() -> None:
        dummy = asyncio.create_task(asyncio.sleep(60))
        scheduler._tasks["agent-off"] = dummy
        scheduler.reconcile()
        await asyncio.sleep(0)
        assert dummy.cancelled()
        assert "agent-off" not in scheduler._tasks
        assert scheduled == ["agent-on"]

    asyncio.run(scenario())
