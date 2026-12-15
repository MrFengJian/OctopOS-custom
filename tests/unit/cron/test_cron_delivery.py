"""CronDeliveryService: canonical checkpoint, channel push, and best-effort extras."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from octop.infra.agents.security.hitl_session import HitlSessionPolicy, HitlSessionPolicyStore
from octop.infra.cron.delivery import (
    CronDeliveryCommand,
    CronDeliveryService,
    command_from_row,
)
from octop.infra.cron.script_run import ScriptRunError, ScriptRunResult
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.agents import AgentRepo
from octop.infra.db.repos.sessions import SessionRepo
from octop.infra.db.repos.thread_messages import ThreadMessageRepo
from octop.infra.db.repos.threads import ThreadRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.gateway.threads import ThreadRegistry


def _command(**overrides: object) -> CronDeliveryCommand:
    values: dict[str, object] = {
        "cron_id": "j1",
        "cron_name": "喝水提醒",
        "agent_id": "a1",
        "user_id": 1,
        "session_key": "sk",
        "prompt": "记得喝水",
        "fresh_thread": False,
        "task_type": "text",
        "model": None,
        "mcp_servers": (),
    }
    values.update(overrides)
    return CronDeliveryCommand(**values)  # type: ignore[arg-type]


async def _run_locked(_agent_id: str, _session_key: str, operation) -> None:
    await operation()


def _session(*, channel_type: str, thread_id: str = "thr1") -> MagicMock:
    session = MagicMock()
    session.channel_type = channel_type
    session.thread_id = thread_id
    session.user_id = 1
    session.agent_id = "a1"
    session.session_key = "sk"
    session.channel_id = "ch-1"
    return session


def _seed_dashboard_thread(tmp_path: Path, *, thread_id: str) -> tuple[SqlitePool, Any]:
    db = SqlitePool(tmp_path / "octop.db")
    run_migrations(db)
    UserRepo(db).create(username="u", password_hash="h", role="user")
    AgentRepo(db).create(agent_id="a1", user_id=1, name="bot")
    session_key = ThreadRegistry.dashboard_key(agent_id="a1", user_id=1)
    ThreadRepo(db).insert(
        thread_id=thread_id,
        agent_id="a1",
        user_id=1,
        channel_type=ThreadRegistry.CHANNEL_DASHBOARD,
        session_key=session_key,
    )
    SessionRepo(db).upsert(
        session_key=session_key,
        agent_id="a1",
        user_id=1,
        channel_type=ThreadRegistry.CHANNEL_DASHBOARD,
        chat_type=ThreadRegistry.CHAT_TYPE_DM,
        thread_id=thread_id,
    )
    session = SessionRepo(db).get(session_key)
    assert session is not None
    return db, session


@pytest.mark.asyncio
async def test_text_dashboard_appends_checkpoint_before_push() -> None:
    session = _session(channel_type=ThreadRegistry.CHANNEL_DASHBOARD)
    human = HumanMessage(content="Task j1: 喝水提醒 executed.", id="cron:x:human")
    ai = AIMessage(content="记得喝水", id="cron:x:assistant")
    harness = MagicMock()
    agent_manager = MagicMock()
    agent_manager.get_agent.return_value = harness

    order: list[str] = []

    async def append(_thread_id: str, _messages):
        order.append("checkpoint")
        return [human, ai]

    harness.aappend_messages = append

    async def push(*_args, **_kwargs):
        order.append("push")

    async def notify(*_args, **_kwargs):
        order.append("toast")

    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.push_session_text = push
    gateway.notify_dashboard_push = notify

    repos = MagicMock()
    repos.user_repo.get.return_value = MagicMock(locale="en")
    repos.thread_message_repo.append_if_ready.side_effect = lambda *_a, **_k: (
        order.append("project") or 2
    )

    service = CronDeliveryService(gateway=gateway, agent_manager=agent_manager, repos=repos)
    await service.deliver(_command())

    assert order == ["checkpoint", "project", "push", "toast"]
    assert repos.thread_message_repo.append_if_ready.call_args.args[0] == "thr1"


@pytest.mark.asyncio
async def test_text_checkpoint_failure_skips_push() -> None:
    session = _session(channel_type=ThreadRegistry.CHANNEL_DASHBOARD)
    harness = MagicMock()
    harness.aappend_messages = AsyncMock(side_effect=RuntimeError("checkpoint down"))
    agent_manager = MagicMock()
    agent_manager.get_agent.return_value = harness

    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.push_session_text = AsyncMock()
    gateway.notify_dashboard_push = AsyncMock()

    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=agent_manager,
        repos=MagicMock(),
    )
    with pytest.raises(RuntimeError, match="checkpoint down"):
        await service.deliver(_command())
    gateway.push_session_text.assert_not_awaited()
    gateway.notify_dashboard_push.assert_not_awaited()


@pytest.mark.asyncio
async def test_text_projection_and_toast_failure_still_pushes() -> None:
    session = _session(channel_type=ThreadRegistry.CHANNEL_DASHBOARD)
    harness = MagicMock()
    harness.aappend_messages = AsyncMock(
        return_value=[
            HumanMessage(content="h", id="cron:x:human"),
            AIMessage(content="记得喝水", id="cron:x:assistant"),
        ]
    )
    agent_manager = MagicMock()
    agent_manager.get_agent.return_value = harness

    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.push_session_text = AsyncMock()
    gateway.notify_dashboard_push = AsyncMock(side_effect=RuntimeError("toast down"))

    repos = MagicMock()
    repos.user_repo.get.return_value = MagicMock(locale="zh")
    repos.thread_message_repo.append_if_ready.side_effect = RuntimeError("project down")

    service = CronDeliveryService(gateway=gateway, agent_manager=agent_manager, repos=repos)
    await service.deliver(_command())
    gateway.push_session_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_text_im_skips_checkpoint() -> None:
    session = _session(channel_type="feishu")
    agent_manager = MagicMock()
    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.push_session_text = AsyncMock()
    gateway.notify_dashboard_push = AsyncMock()

    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=agent_manager,
        repos=MagicMock(),
    )
    await service.deliver(_command())
    agent_manager.get_agent.assert_not_called()
    gateway.push_session_text.assert_awaited_once()
    gateway.notify_dashboard_push.assert_not_awaited()


@pytest.mark.asyncio
async def test_allow_all_stamps_managed_mode_without_saving_policy() -> None:
    session = _session(channel_type="feishu")
    seen: dict[str, object] = {}

    async def _stream(_aid: str, request: dict):
        seen["request"] = request
        yield {"type": "token", "content": "done"}

    row = MagicMock()
    row.kind = "managed"
    agent_manager = MagicMock()
    agent_manager.merge_turn_mcp_servers = MagicMock(return_value=None)
    agent_manager.prepare_chat_mcp = AsyncMock(return_value=[])
    agent_manager.stream = _stream
    agent_manager.get_row = MagicMock(return_value=row)
    agent_manager.get_config = MagicMock(return_value={"managed_runner": "codebuddy"})
    store = MagicMock()
    agent_manager._hitl_session_store = store

    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.push_session_text = AsyncMock()
    repos = MagicMock()
    service = CronDeliveryService(gateway=gateway, agent_manager=agent_manager, repos=repos)
    await service.deliver(_command(task_type="agent", prompt="run", allow_all=True))
    request = seen["request"]
    assert isinstance(request, dict)
    assert request["session_mode"] == "bypassPermissions"
    configurable = request["configurable"]
    assert isinstance(configurable, dict)
    assert configurable["acp_permission_mode"] == "yolo"
    store.set.assert_not_called()


def _policy_store() -> tuple[HitlSessionPolicyStore, MagicMock]:
    saved: dict[str, str | None] = {}

    def _save(tid: str, *, hitl_policy: str) -> None:
        saved[tid] = hitl_policy

    repo = MagicMock()
    repo.update_composer.side_effect = _save
    repo.get.side_effect = lambda tid: SimpleNamespace(hitl_policy=saved.get(tid))
    return HitlSessionPolicyStore(repo), repo


def _agent_delivery(
    stream,
    *,
    store: HitlSessionPolicyStore,
    kind: str = "native",
) -> tuple[CronDeliveryService, MagicMock]:
    session = _session(channel_type="feishu")
    row = MagicMock()
    row.kind = kind
    agent_manager = MagicMock()
    agent_manager.merge_turn_mcp_servers = MagicMock(return_value=None)
    agent_manager.prepare_chat_mcp = AsyncMock(return_value=[])
    agent_manager.stream = stream
    agent_manager.get_row = MagicMock(return_value=row)
    agent_manager.get_config = MagicMock(return_value={"managed_runner": "codebuddy"})
    agent_manager._hitl_session_store = store
    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.push_session_text = AsyncMock()
    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=agent_manager,
        repos=MagicMock(),
    )
    return service, gateway


@pytest.mark.asyncio
async def test_native_allow_all_applies_only_during_the_run() -> None:
    store, repo = _policy_store()
    seen: dict[str, object] = {}

    async def _stream(_aid: str, request: dict):
        seen["request"] = request
        seen["bash"] = store.allows("thr1", "bash")
        seen["question"] = store.allows("thr1", "ask_user_question")
        yield {"type": "token", "content": "done"}

    service, gateway = _agent_delivery(_stream, store=store)
    await service.deliver(_command(task_type="agent", prompt="run", allow_all=True))
    request = seen["request"]
    assert isinstance(request, dict)
    assert "session_mode" not in request
    assert seen["bash"] is True
    assert seen["question"] is False
    assert store.allows("thr1", "bash") is False
    repo.update_composer.assert_not_called()
    gateway.push_session_text.assert_awaited()


@pytest.mark.asyncio
async def test_allow_all_off_masks_the_saved_policy_for_the_run() -> None:
    store, repo = _policy_store()
    store.set("thr1", HitlSessionPolicy(mode="allow_all"))
    repo.update_composer.reset_mock()
    seen: dict[str, bool] = {}

    async def _stream(_aid: str, request: dict):
        seen["during"] = store.allows("thr1", "bash")
        assert "session_mode" not in request
        yield {"type": "token", "content": "done"}

    service, _gateway = _agent_delivery(_stream, store=store)
    await service.deliver(_command(task_type="agent", prompt="run", allow_all=False))
    assert seen["during"] is False
    assert store.allows("thr1", "bash") is True
    repo.update_composer.assert_not_called()


@pytest.mark.asyncio
async def test_managed_allow_all_still_fails_when_the_run_asks() -> None:
    store, repo = _policy_store()

    async def _stream(_aid: str, _request: dict):
        yield {"type": "token", "content": "partial"}
        yield {"type": "hitl_required"}

    service, gateway = _agent_delivery(_stream, store=store, kind="managed")
    with pytest.raises(RuntimeError, match="interaction"):
        await service.deliver(_command(task_type="agent", prompt="run", allow_all=True))
    gateway.push_session_text.assert_not_awaited()
    repo.update_composer.assert_not_called()


def _script_service(
    *,
    agent_kind: str = "expert",
    config_json: str | None = None,
    allowed_backends: str | None = None,
) -> tuple[CronDeliveryService, MagicMock]:
    from types import SimpleNamespace

    session = _session(channel_type="feishu")
    agent_manager = MagicMock()
    agent_manager.workspace_for_agent = MagicMock(return_value=object())
    agent_row = SimpleNamespace(
        agent_id="a1",
        user_id=1,
        kind=agent_kind,
        config_json=config_json,
    )
    agent_manager.get_row = MagicMock(return_value=agent_row)
    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.push_session_text = AsyncMock()
    repos = MagicMock()
    repos.user_repo.get.return_value = None
    repos.agent_repo.get.return_value = agent_row
    repos.user_policy_repo.get.return_value = allowed_backends
    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=agent_manager,
        repos=repos,
    )
    return service, gateway


@pytest.mark.asyncio
async def test_script_pushes_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run(**_kwargs: object) -> ScriptRunResult:
        return ScriptRunResult(exit_code=0, stdout="hello\n", stderr="")

    monkeypatch.setattr("octop.infra.cron.delivery.run_cron_script", _run)
    service, gateway = _script_service()
    await service.deliver(
        _command(
            task_type="script",
            prompt="print('hello')",
            script_lang="python",
            script_source="inline",
        )
    )
    assert gateway.push_session_text.await_args.args[1] == "hello"


@pytest.mark.asyncio
async def test_script_empty_stdout_pushes_a_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run(**_kwargs: object) -> ScriptRunResult:
        return ScriptRunResult(exit_code=0, stdout=" \n", stderr="")

    monkeypatch.setattr("octop.infra.cron.delivery.run_cron_script", _run)
    service, gateway = _script_service()
    await service.deliver(
        _command(
            task_type="script",
            prompt="pass",
            cron_name="夜间脚本",
            script_lang="python",
            script_source="inline",
        )
    )
    text = gateway.push_session_text.await_args.args[1]
    assert "夜间脚本" in text
    assert "没有输出" in text


@pytest.mark.asyncio
async def test_script_failure_does_not_push(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run(**_kwargs: object) -> ScriptRunResult:
        return ScriptRunResult(exit_code=2, stdout="", stderr="boom")

    monkeypatch.setattr("octop.infra.cron.delivery.run_cron_script", _run)
    service, gateway = _script_service()
    with pytest.raises(RuntimeError, match="boom"):
        await service.deliver(
            _command(
                task_type="script",
                prompt="raise SystemExit(2)",
                script_lang="python",
                script_source="inline",
            )
        )
    gateway.push_session_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_script_missing_interpreter_is_localized(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run(**_kwargs: object) -> ScriptRunResult:
        raise ScriptRunError("interpreter_missing", "python")

    monkeypatch.setattr("octop.infra.cron.delivery.run_cron_script", _run)
    service, gateway = _script_service()
    with pytest.raises(RuntimeError, match="python"):
        await service.deliver(
            _command(
                task_type="script",
                prompt="print(1)",
                script_lang="python",
                script_source="inline",
            )
        )
    gateway.push_session_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_script_delivery_rechecks_allowed_backend_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    async def _run(**_kwargs: object) -> ScriptRunResult:
        nonlocal called
        called = True
        return ScriptRunResult(exit_code=0, stdout="nope", stderr="")

    monkeypatch.setattr("octop.infra.cron.delivery.run_cron_script", _run)
    service, gateway = _script_service(allowed_backends="filesystem")
    with pytest.raises(RuntimeError, match="local_shell"):
        await service.deliver(
            _command(
                task_type="script",
                prompt="echo rce",
                script_lang="bash",
                script_source="inline",
            )
        )
    assert called is False
    gateway.push_session_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_script_delivery_rejects_filesystem_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    async def _run(**_kwargs: object) -> ScriptRunResult:
        nonlocal called
        called = True
        return ScriptRunResult(exit_code=0, stdout="nope", stderr="")

    monkeypatch.setattr("octop.infra.cron.delivery.run_cron_script", _run)
    service, gateway = _script_service(config_json='{"backend":{"type":"filesystem"}}')
    with pytest.raises(RuntimeError, match="不支持执行脚本"):
        await service.deliver(
            _command(
                task_type="script",
                prompt="echo rce",
                script_lang="bash",
                script_source="inline",
            )
        )
    assert called is False
    gateway.push_session_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_script_backend_unsupported_error_is_localized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run(**_kwargs: object) -> ScriptRunResult:
        raise ScriptRunError("backend_unsupported")

    monkeypatch.setattr("octop.infra.cron.delivery.run_cron_script", _run)
    service, gateway = _script_service(config_json='{"backend":{"type":"opensandbox"}}')
    with pytest.raises(RuntimeError, match="远程沙箱尚未运行"):
        await service.deliver(
            _command(
                task_type="script",
                prompt="print(1)",
                script_lang="python",
                script_source="inline",
            )
        )
    gateway.push_session_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_hitl_does_not_push() -> None:
    session = _session(channel_type=ThreadRegistry.CHANNEL_DASHBOARD)

    async def _stream(_aid: str, _request: dict):
        yield {"type": "token", "content": "partial"}
        yield {"type": "hitl_required"}

    agent_manager = MagicMock()
    agent_manager.merge_turn_mcp_servers = MagicMock(return_value=None)
    agent_manager.prepare_chat_mcp = AsyncMock(return_value=[])
    agent_manager.stream = _stream
    agent_manager.get_row = MagicMock(return_value=None)

    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.push_session_text = AsyncMock()

    repos = MagicMock()
    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=agent_manager,
        repos=repos,
    )
    with pytest.raises(RuntimeError, match="interaction"):
        await service.deliver(_command(task_type="agent", prompt="run"))
    gateway.push_session_text.assert_not_awaited()
    projected = repos.thread_message_repo.append_if_ready.call_args.args[1]
    assert projected[0].role == "human"
    assert "run" in projected[0].message_json


@pytest.mark.asyncio
async def test_agent_empty_reply_does_not_push() -> None:
    session = _session(channel_type="feishu")

    async def _stream(_aid: str, _request: dict):
        yield {"type": "token", "content": "   "}

    agent_manager = MagicMock()
    agent_manager.merge_turn_mcp_servers = MagicMock(return_value=None)
    agent_manager.prepare_chat_mcp = AsyncMock(return_value=[])
    agent_manager.stream = _stream
    agent_manager.get_row = MagicMock(return_value=None)

    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.push_session_text = AsyncMock()

    repos = MagicMock()
    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=agent_manager,
        repos=repos,
    )
    with pytest.raises(RuntimeError, match="no visible response"):
        await service.deliver(_command(task_type="agent", prompt="run"))
    gateway.push_session_text.assert_not_awaited()
    projected = repos.thread_message_repo.append_if_ready.call_args.args[1]
    assert projected[0].role == "human"
    assert "run" in projected[0].message_json


@pytest.mark.asyncio
async def test_agent_strips_orphan_thinking_prefix() -> None:
    session = _session(channel_type="weixin")

    async def _stream(_aid: str, _request: dict):
        yield {"type": "token", "content": "internal reasoning"}
        yield {"type": "token", "content": "</think>"}
        yield {"type": "token", "content": "最终学习内容"}

    agent_manager = MagicMock()
    agent_manager.merge_turn_mcp_servers = MagicMock(return_value=None)
    agent_manager.prepare_chat_mcp = AsyncMock(return_value=[])
    agent_manager.stream = _stream
    agent_manager.get_row = MagicMock(return_value=None)

    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.push_session_text = AsyncMock()

    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=agent_manager,
        repos=MagicMock(),
    )
    await service.deliver(_command(task_type="agent", prompt="run"))
    assert gateway.push_session_text.await_args.args[1] == "最终学习内容"


@pytest.mark.asyncio
async def test_delivery_binds_channel_to_latest_conversation(tmp_path: Path) -> None:
    db = SqlitePool(tmp_path / "octop.db")
    run_migrations(db)
    UserRepo(db).create(username="u", password_hash="h", role="user")
    AgentRepo(db).create(agent_id="a1", user_id=1, name="bot")
    session_key = ThreadRegistry.dashboard_key(agent_id="a1", user_id=1)
    threads = ThreadRepo(db)
    threads.insert(
        thread_id="thr_open",
        agent_id="a1",
        user_id=1,
        channel_type=ThreadRegistry.CHANNEL_DASHBOARD,
        session_key=session_key,
        title="正在看的旧对话",
        last_active=10,
    )
    threads.insert(
        thread_id="thr_latest",
        agent_id="a1",
        user_id=1,
        channel_type=ThreadRegistry.CHANNEL_DASHBOARD,
        session_key=session_key,
        title="最近一次会话",
        last_active=20,
    )
    threads.insert(
        thread_id="thr_blank",
        agent_id="a1",
        user_id=1,
        channel_type=ThreadRegistry.CHANNEL_DASHBOARD,
        session_key=session_key,
        title="空白新对话",
        last_active=0,
    )
    SessionRepo(db).upsert(
        session_key=session_key,
        agent_id="a1",
        user_id=1,
        channel_type=ThreadRegistry.CHANNEL_DASHBOARD,
        chat_type=ThreadRegistry.CHAT_TYPE_DM,
        thread_id="thr_open",
    )
    registry = ThreadRegistry(session_repo=SessionRepo(db), thread_repo=threads)

    seen: list[str] = []

    async def append(thread_id: str, _messages):
        seen.append(thread_id)
        return [
            HumanMessage(content="h", id="cron:x:human"),
            AIMessage(content="记得喝水", id="cron:x:assistant"),
        ]

    harness = MagicMock()
    harness.aappend_messages = append
    agent_manager = MagicMock()
    agent_manager.get_agent.return_value = harness

    gateway = MagicMock()
    gateway.thread_registry = registry
    gateway.run_in_session = _run_locked
    gateway.require_session = lambda _agent_id, key: registry.get_session(key)
    gateway.push_session_text = AsyncMock()
    gateway.notify_dashboard_push = AsyncMock()

    repos = MagicMock()
    repos.user_repo.get.return_value = MagicMock(locale="zh")
    repos.thread_message_repo.append_if_ready.return_value = 2

    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=agent_manager,
        repos=repos,
    )
    await service.deliver(_command(session_key=session_key))

    assert seen == ["thr_latest"]
    bound = registry.get_session(session_key)
    assert bound is not None
    assert bound.thread_id == "thr_latest"


@pytest.mark.asyncio
async def test_delivery_pins_historical_thread(tmp_path: Path) -> None:
    db = SqlitePool(tmp_path / "octop.db")
    run_migrations(db)
    UserRepo(db).create(username="u", password_hash="h", role="user")
    AgentRepo(db).create(agent_id="a1", user_id=1, name="bot")
    session_key = ThreadRegistry.dashboard_key(agent_id="a1", user_id=1)
    threads = ThreadRepo(db)
    threads.insert(
        thread_id="thr_old",
        agent_id="a1",
        user_id=1,
        channel_type=ThreadRegistry.CHANNEL_DASHBOARD,
        session_key=session_key,
        title="历史会话",
        last_active=10,
    )
    threads.insert(
        thread_id="thr_latest",
        agent_id="a1",
        user_id=1,
        channel_type=ThreadRegistry.CHANNEL_DASHBOARD,
        session_key=session_key,
        title="最近一次会话",
        last_active=20,
    )
    SessionRepo(db).upsert(
        session_key=session_key,
        agent_id="a1",
        user_id=1,
        channel_type=ThreadRegistry.CHANNEL_DASHBOARD,
        chat_type=ThreadRegistry.CHAT_TYPE_DM,
        thread_id="thr_latest",
    )
    registry = ThreadRegistry(session_repo=SessionRepo(db), thread_repo=threads)
    seen: list[str] = []

    async def append(thread_id: str, _messages):
        seen.append(thread_id)
        return [
            HumanMessage(content="h", id="cron:x:human"),
            AIMessage(content="记得喝水", id="cron:x:assistant"),
        ]

    harness = MagicMock()
    harness.aappend_messages = append
    agent_manager = MagicMock()
    agent_manager.get_agent.return_value = harness
    gateway = MagicMock()
    gateway.thread_registry = registry
    gateway.run_in_session = _run_locked
    gateway.require_session = lambda _agent_id, key: registry.get_session(key)
    gateway.push_session_text = AsyncMock()
    gateway.notify_dashboard_push = AsyncMock()
    repos = MagicMock()
    repos.user_repo.get.return_value = MagicMock(locale="zh")
    repos.thread_message_repo.append_if_ready.return_value = 2

    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=agent_manager,
        repos=repos,
    )
    await service.deliver(_command(session_key="thread:thr_old"))

    assert seen == ["thr_old"]
    bound = registry.get_session(session_key)
    assert bound is not None
    assert bound.thread_id == "thr_old"


@pytest.mark.asyncio
async def test_fresh_thread_does_not_return_to_latest_conversation(tmp_path: Path) -> None:
    db = SqlitePool(tmp_path / "octop.db")
    run_migrations(db)
    UserRepo(db).create(username="u", password_hash="h", role="user")
    AgentRepo(db).create(agent_id="a1", user_id=1, name="bot")
    session_key = ThreadRegistry.dashboard_key(agent_id="a1", user_id=1)
    threads = ThreadRepo(db)
    threads.insert(
        thread_id="thr_latest",
        agent_id="a1",
        user_id=1,
        channel_type=ThreadRegistry.CHANNEL_DASHBOARD,
        session_key=session_key,
        last_active=20,
    )
    SessionRepo(db).upsert(
        session_key=session_key,
        agent_id="a1",
        user_id=1,
        channel_type=ThreadRegistry.CHANNEL_DASHBOARD,
        chat_type=ThreadRegistry.CHAT_TYPE_DM,
        thread_id="thr_latest",
        channel_subject_id="1",
        channel_chat_type=ThreadRegistry.CHAT_TYPE_DM,
    )
    registry = ThreadRegistry(session_repo=SessionRepo(db), thread_repo=threads)

    seen: list[str] = []

    async def append(thread_id: str, _messages):
        seen.append(thread_id)
        return [
            HumanMessage(content="h", id="cron:x:human"),
            AIMessage(content="记得喝水", id="cron:x:assistant"),
        ]

    harness = MagicMock()
    harness.aappend_messages = append
    agent_manager = MagicMock()
    agent_manager.get_agent.return_value = harness

    gateway = MagicMock()
    gateway.thread_registry = registry
    gateway.run_in_session = _run_locked
    gateway.require_session = lambda _agent_id, key: registry.get_session(key)
    gateway.push_session_text = AsyncMock()
    gateway.notify_dashboard_push = AsyncMock()

    repos = MagicMock()
    repos.user_repo.get.return_value = MagicMock(locale="zh")
    repos.thread_message_repo.append_if_ready.return_value = 2

    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=agent_manager,
        repos=repos,
    )
    await service.deliver(_command(session_key=session_key, fresh_thread=True))

    assert seen and seen[0] != "thr_latest"
    bound = registry.get_session(session_key)
    assert bound is not None
    assert bound.thread_id == seen[0]


@pytest.mark.asyncio
async def test_fresh_thread_checks_session_before_reset() -> None:
    session = _session(channel_type="feishu")
    order: list[str] = []

    async def reset(_key: str) -> str:
        order.append("reset")
        return "thr_new"

    def require(_agent_id: str, _key: str):
        order.append("require")
        return session

    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.thread_registry.reset_by_session_key = reset
    gateway.require_session = require
    gateway.push_session_text = AsyncMock()

    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=MagicMock(),
        repos=MagicMock(),
    )
    await service.deliver(_command(fresh_thread=True, task_type="text"))
    assert order == ["require", "reset", "require"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fresh_thread", [False, True])
async def test_wrong_user_rejects_session(fresh_thread: bool) -> None:
    session = _session(channel_type="dashboard")
    session.user_id = 9
    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.push_session_text = AsyncMock()

    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=MagicMock(),
        repos=MagicMock(),
    )
    with pytest.raises(ValueError, match="does not belong to user"):
        await service.deliver(_command(fresh_thread=fresh_thread))
    gateway.thread_registry.reset_by_session_key.assert_not_called()
    gateway.push_session_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_im_session_requires_a_new_delivery_target() -> None:
    gateway = MagicMock()
    gateway.thread_registry.get_session.return_value = None
    repos = MagicMock()
    repos.user_repo.get.return_value = SimpleNamespace(locale="en")
    service = CronDeliveryService(gateway=gateway, agent_manager=MagicMock(), repos=repos)

    with pytest.raises(ValueError, match="Choose a delivery target"):
        await service.deliver(_command(session_key="a1:telegram:-100123:group"))

    gateway.thread_registry.get_or_create_by_key.assert_not_called()
    gateway.run_in_session.assert_not_called()


@pytest.mark.asyncio
async def test_dashboard_text_projects_into_real_sqlite(tmp_path: Path) -> None:
    db, session = _seed_dashboard_thread(tmp_path, thread_id="thr_hist")

    human = HumanMessage(
        content="Task j1: 喝水提醒 executed.",
        id="cron:01TESTHUMAN00000000000000:human",
    )
    ai = AIMessage(content="记得喝水", id="cron:01TESTHUMAN00000000000000:assistant")
    harness = MagicMock()
    harness.aappend_messages = AsyncMock(return_value=[human, ai])
    agent_manager = MagicMock()
    agent_manager.get_agent.return_value = harness

    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.thread_registry = ThreadRegistry(
        session_repo=SessionRepo(db), thread_repo=ThreadRepo(db)
    )
    gateway.push_session_text = AsyncMock()
    gateway.notify_dashboard_push = AsyncMock()

    repos = MagicMock()
    repos.user_repo = UserRepo(db)
    repos.thread_message_repo = ThreadMessageRepo(db)

    service = CronDeliveryService(gateway=gateway, agent_manager=agent_manager, repos=repos)
    await service.deliver(_command(session_key=session.session_key))

    page, _has_more = ThreadMessageRepo(db).page("thr_hist", limit=10)
    assert [row.role for row in page] == ["human", "ai"]
    assert page[0].message_id == human.id
    assert page[1].message_id == ai.id
    assert "j1" in page[0].message_json
    assert "记得喝水" in page[1].message_json
    titled = ThreadRepo(db).get("thr_hist")
    assert titled is not None
    assert titled.title == "喝水提醒"
    gateway.push_session_text.assert_awaited_once()
    db.close()


@pytest.mark.asyncio
async def test_agent_failure_projects_the_prompt(tmp_path: Path) -> None:
    """A run that dies mid-stream must not leave an empty conversation (#516)."""
    db, session = _seed_dashboard_thread(tmp_path, thread_id="thr_fail")

    async def _stream(_aid: str, _request: dict):
        yield {"type": "token", "content": "先查一下"}
        raise RuntimeError("tool call failed")

    agent_manager = MagicMock()
    agent_manager.merge_turn_mcp_servers = MagicMock(return_value=None)
    agent_manager.prepare_chat_mcp = AsyncMock(return_value=[])
    agent_manager.stream = _stream
    agent_manager.get_row = MagicMock(return_value=None)

    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.thread_registry = ThreadRegistry(
        session_repo=SessionRepo(db), thread_repo=ThreadRepo(db)
    )
    gateway.push_session_text = AsyncMock()
    gateway.notify_dashboard_push = AsyncMock()

    repos = MagicMock()
    repos.user_repo = UserRepo(db)
    repos.thread_message_repo = ThreadMessageRepo(db)

    service = CronDeliveryService(gateway=gateway, agent_manager=agent_manager, repos=repos)
    with pytest.raises(RuntimeError, match="tool call failed"):
        await service.deliver(
            _command(task_type="agent", prompt="记得喝水", session_key=session.session_key)
        )

    gateway.push_session_text.assert_not_awaited()
    page, _has_more = ThreadMessageRepo(db).page("thr_fail", limit=10)
    assert [row.role for row in page] == ["human", "ai"]
    assert "记得喝水" in page[0].message_json
    assert "先查一下" in page[1].message_json
    titled = ThreadRepo(db).get("thr_fail")
    assert titled is not None
    assert titled.title == "喝水提醒"
    db.close()


# ---------------------------------------------------------------------------
# Team drive wakes (meta.kind = team_drive)
# ---------------------------------------------------------------------------


def _wake_repos() -> MagicMock:
    repos = MagicMock()
    repos.team_task_repo.list_by_team = MagicMock(return_value=[])
    repos.user_repo.get.return_value = MagicMock(locale="en", role="user")
    return repos


def _wake_agent_manager(stream) -> MagicMock:
    agent_manager = MagicMock()
    agent_manager.merge_turn_mcp_servers = MagicMock(return_value=None)
    agent_manager.prepare_chat_mcp = AsyncMock(return_value=[])
    agent_manager.stream = stream
    agent_manager.get_row = MagicMock(return_value=None)
    agent_manager.get_agent = MagicMock(return_value=MagicMock())
    return agent_manager


def _wake_command(prompt: str, **overrides: object) -> CronDeliveryCommand:
    return _command(
        task_type="agent",
        prompt=prompt,
        meta={"kind": "team_drive"},
        **overrides,
    )


def _wire_text_of(item: Any) -> str:
    data = json.loads(item.message_json)
    return data.get("data", {}).get("content") or ""


@pytest.mark.asyncio
async def test_wake_with_tool_calls_projects_without_wake_frame() -> None:
    session = _session(channel_type=ThreadRegistry.CHANNEL_DASHBOARD)
    prompt = "[Drive loop wake] review tasks"

    async def _stream(_aid: str, _request: dict):
        yield {"type": "tool_call_chunk"}
        yield {
            "type": "state_update",
            "data": {
                "messages": [
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": "Dispatched 2 tasks"},
                ]
            },
        }
        yield {"type": "token", "content": "Dispatched 2 tasks"}

    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.push_session_text = AsyncMock()
    gateway.notify_dashboard_push = AsyncMock()

    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=_wake_agent_manager(_stream),
        repos=_wake_repos(),
    )
    await service.deliver(_wake_command(prompt))

    gateway.push_session_text.assert_awaited_once()
    assert gateway.push_session_text.call_args.args[1] == "Dispatched 2 tasks"
    gateway.notify_dashboard_push.assert_awaited_once()
    projected = (
        service._repos.thread_message_repo.append_if_ready.call_args.args[1]  # noqa: SLF001
    )
    texts = [_wire_text_of(item) for item in projected]
    assert prompt not in texts
    assert "Dispatched 2 tasks" in texts


@pytest.mark.asyncio
async def test_wake_noop_is_invisible() -> None:
    """A wake with no tool call leaves no projection, push, or toast."""
    session = _session(channel_type=ThreadRegistry.CHANNEL_DASHBOARD)

    async def _stream(_aid: str, _request: dict):
        yield {"type": "token", "content": "Nothing to do this wake."}

    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.push_session_text = AsyncMock()
    gateway.notify_dashboard_push = AsyncMock()

    repos = _wake_repos()
    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=_wake_agent_manager(_stream),
        repos=repos,
    )
    await service.deliver(_wake_command("wake"))

    repos.thread_message_repo.append_if_ready.assert_not_called()
    gateway.push_session_text.assert_not_awaited()
    gateway.notify_dashboard_push.assert_not_awaited()


@pytest.mark.asyncio
async def test_wake_with_tools_but_empty_reply_still_projects() -> None:
    session = _session(channel_type=ThreadRegistry.CHANNEL_DASHBOARD)

    async def _stream(_aid: str, _request: dict):
        yield {"type": "tool_call_chunk"}
        yield {"type": "token", "content": "   "}

    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.push_session_text = AsyncMock()
    gateway.notify_dashboard_push = AsyncMock()

    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=_wake_agent_manager(_stream),
        repos=_wake_repos(),
    )
    await service.deliver(_wake_command("wake"))

    gateway.push_session_text.assert_not_awaited()
    gateway.notify_dashboard_push.assert_not_awaited()
    service._repos.thread_message_repo.append_if_ready.assert_called()  # noqa: SLF001


def test_command_from_row_parses_meta() -> None:
    from types import SimpleNamespace

    row = SimpleNamespace(
        cron_id="j9",
        name="drive",
        agent_id="t1",
        user_id=1,
        session_key="sk",
        prompt="p",
        fresh_thread=0,
        task_type="agent",
        model=None,
        mcp_servers=[],
        meta={"kind": "team_drive"},
    )
    assert command_from_row(row).meta == {"kind": "team_drive"}

    bare = SimpleNamespace(
        cron_id="j9",
        name="drive",
        agent_id="t1",
        user_id=1,
        session_key="sk",
        prompt="p",
        fresh_thread=0,
        task_type="agent",
        model=None,
        mcp_servers=[],
    )
    assert command_from_row(bare).meta == {}


# ---------------------------------------------------------------------------
# Cron × HITL suspension (§7.3/§7.4-2)
# ---------------------------------------------------------------------------


def _hitl_gateway(stream, *, task_id: str | None = "t1") -> tuple[MagicMock, MagicMock]:
    session = _session(channel_type=ThreadRegistry.CHANNEL_DASHBOARD)
    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.push_session_text = AsyncMock()
    gateway.notify_dashboard_push = AsyncMock()
    gateway.notify_hitl_pending = AsyncMock()

    from types import SimpleNamespace

    record = SimpleNamespace(pending_id="p1", created_at=time.time(), task_id=task_id)
    coordinator = MagicMock()
    coordinator.register_from_request = MagicMock(return_value=record)
    gateway.processor.hitl_coordinator = coordinator
    return session, gateway


@pytest.mark.asyncio
async def test_cron_hitl_suspends_instead_of_failing() -> None:
    """§7.3 gate: a cron turn that hits HITL registers + notifies, not raises."""

    session, gateway = _hitl_gateway(None)

    async def _stream(_aid: str, _request: dict):
        yield {"type": "tool_call_chunk"}
        yield {
            "type": "hitl_required",
            "request": {
                "action_requests": [
                    {"name": "execute", "args": {"command": "rm -rf"}, "description": "d"}
                ]
            },
        }

    repos = _wake_repos()
    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=_wake_agent_manager(_stream),
        repos=repos,
    )
    command = _command(task_type="agent", prompt="run it", session_key=session.session_key)
    await service.deliver(command)  # must not raise

    gateway.processor.hitl_coordinator.register_from_request.assert_called_once()
    raw, kwargs = gateway.processor.hitl_coordinator.register_from_request.call_args
    assert raw[0]["action_requests"][0]["name"] == "execute"
    ctx = kwargs["ctx"]
    assert ctx.thread_id == session.thread_id
    assert ctx.session_key == command.session_key
    frame = gateway.notify_hitl_pending.call_args.args[1]
    assert frame["type"] == "approval_required"
    assert frame["pending_id"] == "p1"
    assert frame["thread_id"] == session.thread_id
    assert frame["deep_link"] == f"/chat/{command.agent_id}/{session.thread_id}"
    # Non-team cron: team_id absent.
    assert frame["team_id"] is None
    # The turn still projects (nothing was suppressed for a paused run).
    service._repos.thread_message_repo.append_if_ready.assert_called()  # noqa: SLF001


@pytest.mark.asyncio
async def test_wake_hitl_notifies_team_creator() -> None:
    from types import SimpleNamespace

    session, gateway = _hitl_gateway(None, task_id="t9")

    async def _stream(_aid: str, _request: dict):
        yield {"type": "tool_call_chunk"}
        yield {
            "type": "hitl_required",
            "request": {
                "action_requests": [
                    {
                        "name": "ask_creator",
                        "args": {"questions": [{"question": "buy or build?"}], "task_id": "t9"},
                    }
                ]
            },
        }

    agent_manager = _wake_agent_manager(_stream)
    agent_manager.get_row = MagicMock(return_value=SimpleNamespace(kind="team", default_model=None))
    service = CronDeliveryService(gateway=gateway, agent_manager=agent_manager, repos=_wake_repos())
    await service.deliver(_wake_command("wake"))

    frame = gateway.notify_hitl_pending.call_args.args[1]
    assert frame["team_id"] == "a1"
    assert frame["task_id"] == "t9"
    # The paused wake is not a noop (the push below proves the code path ran
    # past the noop gate); the only projected content was the wake frame, and
    # the card itself hydrates via the pending payload, not projection.
    service._repos.thread_message_repo.append_if_ready.assert_not_called()  # noqa: SLF001


@pytest.mark.asyncio
async def test_hitl_duplicate_escalation_skips_push() -> None:
    """register() returning an older pause means the creator was already pinged."""
    from types import SimpleNamespace

    session, gateway = _hitl_gateway(None)
    old = SimpleNamespace(pending_id="p1", created_at=time.time() - 120.0, task_id="t1")
    gateway.processor.hitl_coordinator.register_from_request = MagicMock(return_value=old)

    async def _stream(_aid: str, _request: dict):
        yield {"type": "tool_call_chunk"}
        yield {"type": "hitl_required", "request": {"action_requests": []}}

    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=_wake_agent_manager(_stream),
        repos=_wake_repos(),
    )
    await service.deliver(_wake_command("wake"))
    gateway.processor.hitl_coordinator.register_from_request.assert_called_once()
    gateway.notify_hitl_pending.assert_not_awaited()


@pytest.mark.asyncio
async def test_session_write_approved_unlocks_write_scope() -> None:
    """§7.4-5: an approved mail-write releases a cron job that opted in."""
    from types import SimpleNamespace

    from octop.infra.connectors.gateway.adapters.agently_cli import writes_allowed

    seen: dict[str, bool] = {}

    async def _stream(_aid: str, _request: dict):
        seen["writes"] = writes_allowed()
        yield {"type": "token", "content": "sent"}

    repos = _wake_repos()
    repos.hitl_repo.list_by_session = MagicMock(
        return_value=[
            SimpleNamespace(
                payload={"action_requests": [{"name": "mail_agently_send"}]},
                status="approved",
            )
        ]
    )
    session = _session(channel_type=ThreadRegistry.CHANNEL_DASHBOARD)
    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.push_session_text = AsyncMock()
    gateway.notify_dashboard_push = AsyncMock()
    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=_wake_agent_manager(_stream),
        repos=repos,
    )
    await service.deliver(
        _command(
            task_type="agent",
            prompt="send mail",
            session_key=session.session_key,
            meta={"allow_writes": True},
        )
    )
    assert seen["writes"] is True

    # Without any approved row the run stays write-blocked.
    async def _stream_blocked(_aid: str, _request: dict):
        seen["writes"] = writes_allowed()
        yield {"type": "token", "content": "sent"}

    service._agent_manager.stream = _stream_blocked  # noqa: SLF001
    repos.hitl_repo.list_by_session = MagicMock(return_value=[])
    await service.deliver(
        _command(
            task_type="agent",
            prompt="send mail",
            session_key=session.session_key,
            meta={"allow_writes": True},
        )
    )
    assert seen["writes"] is False


@pytest.mark.asyncio
async def test_agent_usage_source_can_be_overridden() -> None:
    session = _session(channel_type="weixin")

    async def _stream(_aid: str, _request: dict):
        yield {
            "type": "usage",
            "usage": {
                "input_tokens": 10,
                "output_tokens": 2,
                "total_tokens": 12,
            },
        }
        yield {"type": "token", "content": "done"}

    agent_manager = MagicMock()
    agent_manager.merge_turn_mcp_servers = MagicMock(return_value=None)
    agent_manager.prepare_chat_mcp = AsyncMock(return_value=[])
    agent_manager.stream = _stream
    agent_manager.get_row = MagicMock(return_value=None)

    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.push_session_text = AsyncMock()

    repos = MagicMock()
    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=agent_manager,
        repos=repos,
    )
    await service.deliver(_command(task_type="agent", prompt="run", usage_source="external_event"))
    assert repos.usage_repo.record.call_args.kwargs["source"] == "external_event"


def test_write_approval_requires_an_explicit_job_opt_in() -> None:
    """A mail-write approval must not unlock every cron of that session.

    The approval lives in the session, and a cron session is also the agent's
    own DM thread — so an unscoped unlock turned one approval granted in a
    chat into permanent unattended mail rights for every later run of that
    agent. The opt-in is per job.
    """
    service = CronDeliveryService(
        gateway=MagicMock(),
        agent_manager=MagicMock(),
        repos=MagicMock(),
    )
    service._session_write_approved = lambda _session_key: True  # type: ignore[method-assign]

    opted_in = _command(meta={"allow_writes": True})
    plain = _command()
    other = _command(meta={"allow_writes": False})

    assert service._job_write_approved(opted_in) is True
    assert service._job_write_approved(plain) is False
    assert service._job_write_approved(other) is False


def test_write_approval_requires_an_approved_session() -> None:
    """No approval in the session means no write, even for an opted-in job."""
    service = CronDeliveryService(
        gateway=MagicMock(),
        agent_manager=MagicMock(),
        repos=MagicMock(),
    )
    service._session_write_approved = lambda _session_key: False  # type: ignore[method-assign]

    assert service._job_write_approved(_command(meta={"allow_writes": True})) is False


@pytest.mark.asyncio
async def test_plain_cron_stays_write_blocked_after_a_chat_approval() -> None:
    """A chat approval must not hand an unattended cron the right to mail.

    The approval lives in the session, and a cron session is also the agent's
    own DM thread — so without an explicit per-job opt-in, approving one
    message in chat silently unlocked mail writes for every later cron run
    of that agent. This is the end-to-end shape of that defect.
    """
    from types import SimpleNamespace

    from octop.infra.connectors.gateway.adapters.agently_cli import writes_allowed

    seen: dict[str, bool] = {}

    async def _stream(_aid: str, _request: dict):
        seen["writes"] = writes_allowed()
        yield {"type": "token", "content": "sent"}

    repos = _wake_repos()
    repos.hitl_repo.list_by_session = MagicMock(
        return_value=[
            SimpleNamespace(
                payload={"action_requests": [{"name": "mail_agently_send"}]},
                status="approved",
            )
        ]
    )
    session = _session(channel_type=ThreadRegistry.CHANNEL_DASHBOARD)
    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session = MagicMock(return_value=session)
    gateway.push_session_text = AsyncMock()
    gateway.notify_dashboard_push = AsyncMock()
    service = CronDeliveryService(
        gateway=gateway,
        agent_manager=_wake_agent_manager(_stream),
        repos=repos,
    )

    # A plain cron job — no explicit opt-in.
    await service.deliver(
        _command(task_type="agent", prompt="send mail", session_key=session.session_key)
    )

    assert seen["writes"] is False


@pytest.mark.asyncio
async def test_telegram_cron_reloads_topic_routing_from_persisted_session(tmp_path: Path) -> None:
    from octop_gateway.models import ChannelSubject, InboundMessage

    from octop.infra.gateway.gateway import Gateway
    from octop.infra.gateway.process.message_keys import (
        sanitize_im_metadata,
        session_key_from_message,
    )

    db, _ = _seed_dashboard_thread(tmp_path, thread_id="dashboard-thread")
    sessions = SessionRepo(db)
    registry = ThreadRegistry(session_repo=sessions, thread_repo=ThreadRepo(db))
    inbound = InboundMessage(
        channel_type="telegram",
        channel_id="telegram-bot",
        content=[],
        channel_subject=ChannelSubject(subject_id="-100123", chat_type="group"),
        metadata={
            "chat_id": "-100123",
            "chat_type": "group",
            "message_thread_id": 42,
            "topic_isolation": True,
            "message_id": 999,
        },
    )
    key = session_key_from_message(inbound, agent_id="a1")
    await registry.get_or_create_by_key(
        session_key=key,
        agent_id="a1",
        user_id=1,
        channel_type="telegram",
        channel_channel_id="telegram-bot",
        channel_metadata=sanitize_im_metadata(inbound),
    )
    # Cron can create a fresh thread; routing must survive the reset and DB reload.
    await registry.reset_by_session_key(key)
    session = SessionRepo(db).get(key)
    assert session is not None
    gateway = MagicMock()
    gateway.run_in_session = _run_locked
    gateway.require_session.return_value = session
    gateway.push_session_text = AsyncMock()
    gateway.notify_dashboard_push = AsyncMock()
    service = CronDeliveryService(gateway=gateway, agent_manager=MagicMock(), repos=MagicMock())
    await service.deliver(_command(session_key=key))
    delivered_session = gateway.push_session_text.call_args.args[0]
    subject = Gateway._resolve_push_subject(gateway, delivered_session)
    assert subject.metadata["chat_id"] == "-100123"
    assert subject.metadata["message_thread_id"] == 42
    assert subject.metadata["channel_id"] == "telegram-bot"
    assert "message_id" not in subject.metadata
    db.close()
