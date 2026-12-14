"""Cron run history: per-run records and the cron-owned thread marker."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from octop.infra.cron.delivery import CronDeliveryCommand, CronDeliveryService
from octop.infra.cron.job import CronJob
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.agents import AgentRepo
from octop.infra.db.repos.cron import CronJobRepo
from octop.infra.db.repos.sessions import SessionRepo
from octop.infra.db.repos.threads import ThreadRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.gateway.threads import ThreadRegistry


def _db(tmp_path: Path) -> SqlitePool:
    db = SqlitePool(tmp_path / "octop.db")
    run_migrations(db)
    UserRepo(db).create(username="u", password_hash="h", role="user")
    AgentRepo(db).create(agent_id="a1", user_id=1, name="bot")
    return db


async def _run_locked(_agent_id: str, _session_key: str, operation) -> None:
    await operation()


def _service(db: SqlitePool) -> tuple[CronDeliveryService, Any]:
    registry = ThreadRegistry(session_repo=SessionRepo(db), thread_repo=ThreadRepo(db))
    gateway = MagicMock()
    gateway.thread_registry = registry
    gateway.run_in_session = _run_locked
    gateway.require_session = lambda _agent_id, key: SessionRepo(db).get(key)
    gateway.push_session_text = AsyncMock()
    gateway.notify_dashboard_push = AsyncMock()

    harness = MagicMock()
    harness.aappend_messages = AsyncMock(
        return_value=[HumanMessage(content="h"), AIMessage(content="a")]
    )
    agent_manager = MagicMock()
    agent_manager.get_agent.return_value = harness

    repos = MagicMock()
    repos.cron_repo = CronJobRepo(db)
    repos.user_repo.get.return_value = MagicMock(locale="en")
    service = CronDeliveryService(gateway=gateway, agent_manager=agent_manager, repos=repos)
    return service, repos


def _command(**overrides: object) -> CronDeliveryCommand:
    values: dict[str, object] = {
        "cron_id": "j1",
        "cron_name": "每日简报",
        "agent_id": "a1",
        "user_id": 1,
        "session_key": ThreadRegistry.dashboard_key(agent_id="a1", user_id=1),
        "prompt": "跑一下",
        "fresh_thread": False,
        "task_type": "text",
        "model": None,
        "mcp_servers": (),
    }
    values.update(overrides)
    return CronDeliveryCommand(**values)  # type: ignore[arg-type]


def test_migration_adds_run_history_schema(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with db.connect() as conn:
        thread_cols = {r[1] for r in conn.execute("PRAGMA table_info(threads)").fetchall()}
        run_cols = {r[1] for r in conn.execute("PRAGMA table_info(cron_runs)").fetchall()}
    assert "source" in thread_cols
    assert {
        "run_id",
        "cron_id",
        "name",
        "thread_id",
        "status",
        "started_at",
        "finished_at",
    } <= run_cols
    db.close()


def test_run_record_roundtrip(tmp_path: Path) -> None:
    db = _db(tmp_path)
    repo = CronJobRepo(db)
    started = int(time.time()) - 5
    run_id = repo.start_run(
        cron_id="j1", agent_id="a1", user_id=1, name="每日简报", started_at=started
    )
    repo.attach_run_thread(run_id, "thr_1")
    repo.finish_run_record(run_id, status="ok")

    runs = repo.list_runs("j1")
    assert [r.run_id for r in runs] == [run_id]
    assert runs[0].thread_id == "thr_1"
    assert runs[0].status == "ok"
    assert runs[0].started_at == started
    assert runs[0].finished_at is not None
    assert runs[0].to_public_dict()["name"] == "每日简报"

    failed = repo.start_run(cron_id="j1", agent_id="a1", user_id=1, name="每日简报")
    repo.finish_run_record(failed, status="error", error="x" * 5000)
    assert len(repo.list_runs("j1")[0].error or "") == 4000
    db.close()


def test_list_visible_hides_cron_threads(tmp_path: Path) -> None:
    db = _db(tmp_path)
    repo = ThreadRepo(db)
    repo.insert(
        thread_id="thr_user",
        agent_id="a1",
        user_id=1,
        channel_type="dashboard",
        session_key="sk",
    )
    repo.insert(
        thread_id="thr_cron",
        agent_id="a1",
        user_id=1,
        channel_type="dashboard",
        session_key="sk",
    )
    repo.set_source("thr_cron", "cron")

    ids = [t.thread_id for t in repo.list_visible(agent_id="a1", user_id=1)]
    assert ids == ["thr_user"]

    # The record's "open conversation" link keeps the row even beyond the page.
    kept = repo.list_visible(agent_id="a1", user_id=1, limit=1, include_thread_id="thr_cron")
    assert {t.thread_id for t in kept} == {"thr_user", "thr_cron"}
    db.close()


@pytest.mark.asyncio
async def test_fresh_run_marks_thread_and_links_record(tmp_path: Path) -> None:
    db = _db(tmp_path)
    service, repos = _service(db)
    run_id = repos.cron_repo.start_run(cron_id="j1", agent_id="a1", user_id=1, name="每日简报")
    title = "2026-12-14 09:00:00 · 每日简报"

    await service.deliver(_command(fresh_thread=True, run_id=run_id, thread_title=title))

    session = SessionRepo(db).get(_command().session_key)
    assert session is not None
    row = ThreadRepo(db).get(session.thread_id)
    assert row is not None
    assert row.source == "cron"
    assert row.title == title
    runs = repos.cron_repo.list_runs("j1")
    assert runs[0].thread_id == session.thread_id
    db.close()


@pytest.mark.asyncio
async def test_run_into_user_thread_keeps_it_visible(tmp_path: Path) -> None:
    db = _db(tmp_path)
    key = _command().session_key
    ThreadRepo(db).insert(
        thread_id="thr_keep",
        agent_id="a1",
        user_id=1,
        channel_type="dashboard",
        session_key=key,
    )
    SessionRepo(db).upsert(
        session_key=key,
        agent_id="a1",
        user_id=1,
        channel_type="dashboard",
        chat_type="dm",
        thread_id="thr_keep",
    )
    service, repos = _service(db)
    run_id = repos.cron_repo.start_run(cron_id="j1", agent_id="a1", user_id=1, name="每日简报")

    await service.deliver(_command(fresh_thread=False, run_id=run_id, thread_title="ignored"))

    row = ThreadRepo(db).get("thr_keep")
    assert row is not None
    assert row.source is None
    # The run record still links the conversation its output landed in.
    assert repos.cron_repo.list_runs("j1")[0].thread_id == "thr_keep"
    db.close()


@pytest.mark.asyncio
async def test_team_drive_wake_leaves_no_record_or_marker(tmp_path: Path) -> None:
    db = _db(tmp_path)
    service, repos = _service(db)
    run_id = repos.cron_repo.start_run(cron_id="j1", agent_id="a1", user_id=1, name="drive")

    await service.deliver(
        _command(
            fresh_thread=True,
            run_id=run_id,
            thread_title="ignored",
            meta={"kind": "team_drive"},
        )
    )

    session = SessionRepo(db).get(_command().session_key)
    assert session is not None
    row = ThreadRepo(db).get(session.thread_id)
    assert row is not None
    assert row.source is None
    assert repos.cron_repo.list_runs("j1")[0].thread_id is None
    db.close()


def _job(
    db: SqlitePool, *, cron_id: str = "j1", **overrides: object
) -> tuple[CronJob, MagicMock, CronJobRepo]:
    repo = CronJobRepo(db)
    delivery = MagicMock()
    delivery.deliver = AsyncMock()
    values: dict[str, object] = {
        "cron_id": cron_id,
        "name": "每日简报",
        "agent_id": "a1",
        "prompt": "p",
        "fresh_thread": True,
        "session_key": "sk",
        "model": None,
        "task_type": "text",
        "mcp_servers": None,
        "user_id": 1,
        "delivery_service": delivery,
        "cron_repo": repo,
        "audit_repo": MagicMock(),
        "timezone": "Asia/Shanghai",
    }
    values.update(overrides)
    return CronJob(**values), delivery, repo  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_job_run_records_ok_error_and_skips_team_drive(tmp_path: Path) -> None:
    db = _db(tmp_path)
    job, delivery, repo = _job(db)

    assert await job.run() is True
    runs = repo.list_runs("j1")
    assert runs[0].status == "ok"
    assert runs[0].finished_at is not None
    command = delivery.deliver.call_args.args[0]
    assert command.run_id == runs[0].run_id
    assert command.thread_title.endswith("· 每日简报")

    delivery.deliver = AsyncMock(side_effect=RuntimeError("boom"))
    assert await job.run() is True
    failed = repo.list_runs("j1")[0]
    assert failed.status == "error"
    assert failed.error == "boom"

    drive, drive_delivery, _ = _job(db, cron_id="drive1", meta={"kind": "team_drive"})
    assert await drive.run() is True
    assert drive_delivery.deliver.call_args.args[0].run_id is None
    assert repo.list_runs("drive1") == []
    db.close()


def test_thread_title_carries_run_time_first() -> None:
    job = CronJob(
        cron_id="j1",
        name="每日简报",
        agent_id="a1",
        prompt="p",
        fresh_thread=True,
        session_key="sk",
        model=None,
        task_type="text",
        mcp_servers=None,
        user_id=1,
        delivery_service=MagicMock(),
        cron_repo=MagicMock(),
        audit_repo=MagicMock(),
        timezone="Asia/Shanghai",
    )
    # 2026-12-14 01:00:00 UTC == 09:00:00 Asia/Shanghai
    assert job._thread_title(1797210000) == "2026-12-14 09:00:00 · 每日简报"
