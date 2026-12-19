"""Unit tests for the light-app data assistant."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage

from octop.i18n import tr
from octop.infra.apps.assistant import MAX_ASSISTANT_ROUNDS, AppAssistant
from octop.infra.apps.members import AppMemberService
from octop.infra.apps.tasks import AppTaskService
from octop.infra.db.repos.app_tasks import TASK_SUCCEEDED, AppTaskRepo
from octop.infra.db.repos.apps import (
    ASSISTANT_HISTORY_KEEP,
    ASSISTANT_ROLE_ASSISTANT,
    ASSISTANT_ROLE_USER,
)
from octop.infra.db.repos.user_policies import UserPolicyRepo
from octop.infra.errors import ErrorCode, OctopError
from tests.unit.apps.test_service import World, _create, world  # noqa: F401


class _FakeModel:
    """Scripted LLM: pops one AIMessage per ainvoke call."""

    def __init__(self, script: list[AIMessage]) -> None:
        self._script = list(script)
        self.calls: list[list[Any]] = []

    def bind_tools(self, _tools: Any) -> _FakeModel:
        return self

    async def ainvoke(self, messages: list[Any]) -> AIMessage:
        self.calls.append(list(messages))
        return self._script.pop(0)


class _Agents:
    def __init__(self, model: _FakeModel) -> None:
        self.model = model

    def get_agent(self, agent_id: str) -> Any:
        _ = agent_id
        return SimpleNamespace(
            config=SimpleNamespace(pick_default_model_ref=lambda: "test-model"),
            model_factory=SimpleNamespace(get=lambda ref: self.model),
        )


class _AccessAgents(_Agents):
    """Factory returns a ModelAccess-style wrapper (production shape)."""

    def get_agent(self, agent_id: str) -> Any:
        base = super().get_agent(agent_id)
        return SimpleNamespace(
            config=base.config,
            model_factory=SimpleNamespace(get=lambda ref: SimpleNamespace(chat_model=self.model)),
        )


class _UsageRepo:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def record(self, **kwargs: Any) -> int:
        self.rows.append(kwargs)
        return len(self.rows)


def _assistant(
    w: World,
    model: _FakeModel,
    usage: _UsageRepo | None = None,
    agents: _Agents | None = None,
) -> AppAssistant:
    return AppAssistant(
        service=w.service,
        app_repo=w.repo,
        agents=agents or _Agents(model),
        usage_repo=usage,
    )


def _assistant_with_services(w: World, model: _FakeModel) -> AppAssistant:
    return AppAssistant(
        service=w.service,
        app_repo=w.repo,
        agents=_Agents(model),
        member_service=AppMemberService(app_repo=w.repo, user_repo=w.user_repo),
        task_service=AppTaskService(
            app_service=w.service,
            app_repo=w.repo,
            task_repo=AppTaskRepo(w.db),
            agents=_Agents(model),
            policy_repo=UserPolicyRepo(w.db),
            audit_repo=w.audit_repo,
        ),
    )


def _tool_call(name: str, args: dict[str, Any], call_id: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}],
    )


async def _collect(stream: AsyncIterator[dict[str, Any]]) -> list[dict[str, Any]]:
    return [event async for event in stream]


def _final(text: str) -> AIMessage:
    return AIMessage(
        content=text,
        usage_metadata={"input_tokens": 10, "output_tokens": 4, "total_tokens": 14},
    )


async def test_history_round_trip_and_trim(world: World) -> None:  # noqa: F811
    app_id = await _create(world)
    row = world.service.get(app_id)
    assistant = _assistant(world, _FakeModel([]))
    added = ASSISTANT_HISTORY_KEEP + 3
    for i in range(added):
        world.repo.add_assistant_message(
            app_id, world.alice_id, role=ASSISTANT_ROLE_USER, content=f"q{i}"
        )
        world.repo.add_assistant_message(
            app_id, world.alice_id, role=ASSISTANT_ROLE_ASSISTANT, content=f"a{i}"
        )
    # The repo keeps the most recent window per (app, user); the assistant's
    # history() is a 50-message page over it.
    kept = world.repo.list_assistant_messages(app_id, world.alice_id)
    assert len(kept) == ASSISTANT_HISTORY_KEEP
    first_kept = (2 * added - ASSISTANT_HISTORY_KEEP) // 2
    assert kept[0].content == f"q{first_kept}"  # oldest kept, oldest-first order
    turns = assistant.history(row, world.alice_id)
    assert len(turns) == 50
    assert turns[0].content == f"q{added - 25}"  # latest 50 messages = 25 rounds
    assert [t.role for t in turns[-2:]] == [ASSISTANT_ROLE_USER, ASSISTANT_ROLE_ASSISTANT]


async def test_prepare_strips_question_and_resolves_model(world: World) -> None:  # noqa: F811
    app_id = await _create(world)
    row = world.service.get(app_id)
    model = _FakeModel([])
    prepared = _assistant(world, model).prepare(
        row, user_id=world.alice_id, question="  hi there  "
    )
    assert prepared.question == "hi there"
    assert prepared.llm is model
    assert prepared.model_ref == "test-model"


async def test_prepare_unwraps_model_access(world: World) -> None:  # noqa: F811
    """The harness factory wraps the chat model; the loop needs the raw model."""
    app_id = await _create(world)
    row = world.service.get(app_id)
    model = _FakeModel([])
    prepared = _assistant(world, model, agents=_AccessAgents(model)).prepare(
        row, user_id=world.alice_id, question="hi"
    )
    assert prepared.llm is model


async def test_stream_direct_answer_records_history_and_usage(world: World) -> None:  # noqa: F811
    app_id = await _create(world)
    row = world.service.get(app_id)
    usage = _UsageRepo()
    model = _FakeModel([_final("42 units")])
    assistant = _assistant(world, model, usage)
    prepared = assistant.prepare(row, user_id=world.alice_id, question="how many?")
    events = await _collect(assistant.stream(prepared))

    assert [event["type"] for event in events] == ["token", "done"]
    assert events[0]["text"] == "42 units"
    assert events[1]["input_tokens"] == 10
    assert events[1]["output_tokens"] == 4

    turns = assistant.history(row, world.alice_id)
    assert [(t.role, t.content) for t in turns] == [
        (ASSISTANT_ROLE_USER, "how many?"),
        (ASSISTANT_ROLE_ASSISTANT, "42 units"),
    ]
    assert len(usage.rows) == 1
    assert usage.rows[0]["source"] == "app_assistant"
    assert usage.rows[0]["model"] == "test-model"
    assert usage.rows[0]["agent_id"] == row.agent_id


async def test_stream_tool_loop_queries_rows(world: World) -> None:  # noqa: F811
    app_id = await _create(world)
    row = world.service.get(app_id)
    await world.service.append_row(row, {"title": "Cup", "status": "new"})
    tool_call = {
        "name": "app_query_rows",
        "args": {"table": "main", "filters": {"title": "cup"}},
        "id": "c1",
        "type": "tool_call",
    }
    model = _FakeModel([AIMessage(content="", tool_calls=[tool_call]), _final("1 row: Cup")])
    assistant = _assistant(world, model)
    prepared = assistant.prepare(row, user_id=world.alice_id, question="find cup")
    events = await _collect(assistant.stream(prepared))

    assert [event["type"] for event in events] == [
        "tool_start",
        "tool_end",
        "token",
        "done",
    ]
    assert events[0]["name"] == "app_query_rows"
    assert events[0]["arguments"] == {"table": "main", "filters": {"title": "cup"}}
    assert events[1]["status"] == "ok"
    assert "Cup" in events[1]["result"]
    assert events[-1]["rounds"] == 2
    # The tool result fed back to the model contained the filtered row.
    tool_messages = [m for m in model.calls[1] if m.type == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0].tool_call_id == "c1"
    assert "Cup" in tool_messages[0].content
    # The tool call is remembered in history and never replayed as a marker.
    turns = assistant.history(row, world.alice_id)
    assert [step["kind"] for step in turns[-1].process] == ["tool"]
    assert turns[-1].process[0]["name"] == "app_query_rows"
    assert len(turns[-1].citations) == 1
    assert turns[-1].citations[0]["table"] == "main"


async def test_stream_chart_tool_emits_chart_and_persists(world: World) -> None:  # noqa: F811
    app_id = await _create(world)
    row = world.service.get(app_id)
    await world.service.append_row(row, {"title": "Cup", "qty": 2, "status": "new"})
    await world.service.append_row(row, {"title": "Pen", "qty": 3, "status": "new"})
    await world.service.append_row(row, {"title": "Book", "qty": 1, "status": "done"})
    tool_call = {
        "name": "app_chart",
        "args": {
            "chart_type": "bar",
            "x": "status",
            "y": "qty",
            "agg": "sum",
        },
        "id": "chart-1",
        "type": "tool_call",
    }
    model = _FakeModel([AIMessage(content="", tool_calls=[tool_call]), _final("Chart ready")])
    assistant = _assistant(world, model)
    prepared = assistant.prepare(row, user_id=world.alice_id, question="chart it")
    events = await _collect(assistant.stream(prepared))

    assert [event["type"] for event in events] == [
        "tool_start",
        "tool_end",
        "chart",
        "token",
        "done",
    ]
    chart = events[2]["chart"]
    assert chart["type"] == "bar"
    assert chart["series"] == [{"key": "qty", "label": "qty"}]
    assert chart["data"] == [
        {"x": "new", "qty": 5.0},
        {"x": "done", "qty": 1.0},
    ]
    assert events[-1]["charts"] == [chart]

    turns = assistant.history(row, world.alice_id)
    assert turns[-1].content == "Chart ready"
    assert turns[-1].charts == (chart,)

    # The marker must never leak back into the model context.
    follow_up_model = _FakeModel([_final("again")])
    follow_up = _assistant(world, follow_up_model)
    follow_up_prepared = follow_up.prepare(row, user_id=world.alice_id, question="and now?")
    await _collect(follow_up.stream(follow_up_prepared))
    assert all(
        "octop-charts:v1" not in str(message.content) for message in follow_up_model.calls[-1]
    )


async def test_stream_records_thinking_and_tool_steps(world: World) -> None:  # noqa: F811
    app_id = await _create(world)
    row = world.service.get(app_id)
    tool_call = {"name": "app_tables", "args": {}, "id": "c1", "type": "tool_call"}
    first = AIMessage(
        content=[
            {"type": "thinking", "thinking": "Check which tables exist."},
            {"type": "text", "text": "Let me look."},
        ],
        tool_calls=[tool_call],
        additional_kwargs={"reasoning_content": "Check which tables exist."},
        usage_metadata={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
    )
    final = AIMessage(
        content=[{"type": "text", "text": "There is one table."}],
        additional_kwargs={"reasoning_content": "Now summarize."},
        usage_metadata={"input_tokens": 4, "output_tokens": 3, "total_tokens": 7},
    )
    model = _FakeModel([first, final])
    assistant = _assistant(world, model)
    prepared = assistant.prepare(row, user_id=world.alice_id, question="what tables?")
    events = await _collect(assistant.stream(prepared))

    assert [event["type"] for event in events] == [
        "thinking",
        "token",
        "tool_start",
        "tool_end",
        "thinking",
        "token",
        "done",
    ]
    assert events[0]["text"] == "Check which tables exist."
    assert events[2]["name"] == "app_tables"
    assert events[4]["text"] == "Now summarize."

    turns = assistant.history(row, world.alice_id)
    process = turns[-1].process
    assert [step["kind"] for step in process] == ["thinking", "tool", "thinking"]
    assert process[0]["text"] == "Check which tables exist."
    assert process[1]["name"] == "app_tables"
    assert process[1]["status"] == "ok"
    assert process[2]["text"] == "Now summarize."

    # History replay keeps visible Q/A only: no thinking or metadata markers.
    follow_up_model = _FakeModel([_final("again")])
    follow_up = _assistant(world, follow_up_model)
    follow_up_prepared = follow_up.prepare(row, user_id=world.alice_id, question="and now?")
    await _collect(follow_up.stream(follow_up_prepared))
    replayed = str(follow_up_model.calls[-1])
    assert "octop-assistant-meta:v1" not in replayed
    assert "Check which tables exist." not in replayed
    assert "There is one table." in replayed


async def test_stream_marks_failed_tool_steps(world: World) -> None:  # noqa: F811
    app_id = await _create(world)
    row = world.service.get(app_id)
    tool_call = {
        "name": "app_query_rows",
        "args": {"filters": {"nope": "x"}},
        "id": "bad-1",
        "type": "tool_call",
    }
    model = _FakeModel(
        [AIMessage(content="", tool_calls=[tool_call]), _final("Could not query it.")]
    )
    assistant = _assistant(world, model)
    prepared = assistant.prepare(row, user_id=world.alice_id, question="bad query")
    events = await _collect(assistant.stream(prepared))

    tool_end = next(event for event in events if event["type"] == "tool_end")
    assert tool_end["status"] == "error"
    assert "error" in tool_end["result"]
    turns = assistant.history(row, world.alice_id)
    assert turns[-1].process[0]["status"] == "error"


def test_llm_text_and_thinking_handles_tags_and_orphans() -> None:
    from octop.infra.utils.llm_text import llm_text_and_thinking

    paired = AIMessage(content="<think>read the schema</think>\n\nThe answer.")
    assert llm_text_and_thinking(paired) == ("The answer.", "read the schema")

    orphan = AIMessage(content="private reason</think>\n\nVisible")
    assert llm_text_and_thinking(orphan) == ("Visible", "private reason")


async def test_stream_finalizes_after_tool_round_limit(world: World) -> None:  # noqa: F811
    app_id = await _create(world)
    row = world.service.get(app_id)
    call = {"name": "app_tables", "args": {}, "id": "c1", "type": "tool_call"}
    model = _FakeModel(
        [AIMessage(content="", tool_calls=[call]) for _ in range(MAX_ASSISTANT_ROUNDS)]
        + [_final("Based on the data already returned.")]
    )
    assistant = _assistant(world, model)
    prepared = assistant.prepare(row, user_id=world.alice_id, question="loop forever")
    events = await _collect(assistant.stream(prepared))

    assert events[-2]["type"] == "token"
    assert events[-1]["type"] == "done"
    assert events[-1]["rounds"] == MAX_ASSISTANT_ROUNDS
    turns = assistant.history(row, world.alice_id)
    assert turns[-1].content == "Based on the data already returned."


async def test_stream_reports_round_limit_without_final_answer(world: World) -> None:  # noqa: F811
    app_id = await _create(world)
    row = world.service.get(app_id)
    call = {"name": "app_tables", "args": {}, "id": "c1", "type": "tool_call"}
    model = _FakeModel(
        [AIMessage(content="", tool_calls=[call]) for _ in range(MAX_ASSISTANT_ROUNDS)]
        + [_final("")]
    )
    assistant = _assistant(world, model)
    prepared = assistant.prepare(row, user_id=world.alice_id, question="loop forever")
    events = await _collect(assistant.stream(prepared))

    assert events[-1]["type"] == "error"
    assert events[-1]["message"] == tr("light_apps.assistant_round_limit", "zh")
    assert assistant.history(row, world.alice_id) == []


async def test_stream_reports_model_failure(world: World) -> None:  # noqa: F811
    app_id = await _create(world)
    row = world.service.get(app_id)

    class _Broken:
        def bind_tools(self, _tools: Any) -> _Broken:
            return self

        async def ainvoke(self, messages: list[Any]) -> AIMessage:
            _ = messages
            raise RuntimeError("boom")

    agents = _Agents(
        SimpleNamespace(
            config=SimpleNamespace(pick_default_model_ref=lambda: "test-model"),
            model_factory=SimpleNamespace(get=lambda ref: _Broken()),
        )
    )
    assistant = AppAssistant(
        service=world.service, app_repo=world.repo, agents=agents, usage_repo=None
    )
    prepared = assistant.prepare(row, user_id=world.alice_id, question="hi")
    events = await _collect(assistant.stream(prepared))

    assert events == [{"type": "error", "message": tr("light_apps.assistant_failed", "zh")}]
    assert assistant.history(row, world.alice_id) == []


async def test_query_rows_filters_and_paging(world: World) -> None:  # noqa: F811
    app_id = await _create(world)
    row = world.service.get(app_id)
    await world.service.append_row(row, {"title": "Cup", "qty": 3, "status": "new"})
    await world.service.append_row(row, {"title": "Pen", "qty": 1, "status": "done"})

    _, rows, total = await world.service.query_rows(row, filters={"title": "cup"})
    assert total == 1
    assert rows[0]["title"] == "Cup"

    _, rows, total = await world.service.query_rows(row, filters={"status": "done"})
    assert total == 1
    assert rows[0]["title"] == "Pen"

    _, page, total = await world.service.query_rows(row, limit=1, offset=1)
    assert (total, len(page)) == (2, 1)

    with pytest.raises(OctopError) as exc:
        await world.service.query_rows(row, filters={"nope": "x"})
    assert exc.value.code == ErrorCode.APP_SCHEMA_INVALID


async def test_delete_clears_assistant_history(world: World) -> None:  # noqa: F811
    app_id = await _create(world)
    row = world.service.get(app_id)
    world.repo.add_assistant_message(app_id, world.alice_id, role=ASSISTANT_ROLE_USER, content="q")
    assert world.repo.list_assistant_messages(app_id, world.alice_id)
    await world.service.delete(row)
    assert world.repo.list_assistant_messages(app_id, world.alice_id) == []


async def test_stream_members_tool_respects_member_permission(world: World) -> None:  # noqa: F811
    app_id = await _create(world)
    row = world.service.get(app_id)
    world.service.set_collaborators(row, [(world.bob_id, "view")])

    owner = _assistant_with_services(
        world, _FakeModel([_tool_call("app_members", {}, "m1"), _final("ok")])
    )
    prepared = owner.prepare(row, user_id=world.alice_id, question="who is here?")
    events = await _collect(owner.stream(prepared))
    tool_end = next(event for event in events if event["type"] == "tool_end")
    assert tool_end["status"] == "ok"
    payload = json.loads(tool_end["result"])
    assert payload["owner_user_id"] == world.alice_id
    assert [member["user_id"] for member in payload["members"]] == [world.bob_id]
    assert payload["members"][0]["permission"] == "view"
    assert payload["members"][0]["kind"] == "member"

    # A plain view collaborator gets a permission error and no member data.
    denied = _assistant_with_services(
        world, _FakeModel([_tool_call("app_members", {}, "m2"), _final("no")])
    )
    prepared = denied.prepare(row, user_id=world.bob_id, question="who is here?")
    events = await _collect(denied.stream(prepared))
    tool_end = next(event for event in events if event["type"] == "tool_end")
    assert tool_end["status"] == "error"
    payload = json.loads(tool_end["result"])
    assert "permission denied" in payload["error"]
    assert "members" not in payload


async def test_stream_members_tool_allows_agent_owner(world: World) -> None:  # noqa: F811
    row = await world.service.create(
        agent_id=world.agent_id,
        owner_user_id=world.bob_id,
        name="Bob Team",
        columns=[{"name": "title", "type": "string"}],
    )
    # alice owns the agent but not the app; agent owners may still read members.
    assistant = _assistant_with_services(
        world, _FakeModel([_tool_call("app_members", {}, "m1"), _final("ok")])
    )
    prepared = assistant.prepare(row, user_id=world.alice_id, question="who is here?")
    events = await _collect(assistant.stream(prepared))
    tool_end = next(event for event in events if event["type"] == "tool_end")
    assert tool_end["status"] == "ok"
    payload = json.loads(tool_end["result"])
    assert payload["owner_user_id"] == world.bob_id
    assert "error" not in payload


async def test_stream_task_tools_are_row_scoped(world: World) -> None:  # noqa: F811
    app_id = await _create(world)
    row = world.service.get(app_id)
    await world.service.set_table_row_scope(row, table="main", row_scope="user")
    row = world.service.get(app_id)
    _, alice_row = await world.service.append_row_record(
        row, {"title": "Alice", "qty": 1, "status": "new"}, created_by=world.alice_id
    )
    _, bob_row = await world.service.append_row_record(
        row, {"title": "Bob", "qty": 2, "status": "new"}, created_by=world.bob_id
    )
    world.service.set_collaborators(row, [(world.bob_id, "view")])
    task_repo = AppTaskRepo(world.db)
    alice_task = task_repo.create(
        app_id=app_id,
        table_key="main",
        row_id=alice_row.row_id,
        task_type="summarize_row",
        actor_user_id=world.alice_id,
        agent_id=world.agent_id,
    )
    lease = task_repo.claim(alice_task.task_id, now=1000, lease_seconds=30)
    assert lease is not None
    task_repo.finish(
        alice_task.task_id,
        lease_until=lease,
        status=TASK_SUCCEEDED,
        result={"summary": "Alice only " * 400},
        finished_at=1005,
    )
    bob_task = task_repo.create(
        app_id=app_id,
        table_key="main",
        row_id=bob_row.row_id,
        task_type="summarize_row",
        actor_user_id=world.bob_id,
        agent_id=world.agent_id,
    )

    # A view collaborator only lists tasks on rows they can view and cannot read others.
    model = _FakeModel([_tool_call("app_list_tasks", {}, "t1"), _final("ok")])
    assistant = _assistant_with_services(world, model)
    prepared = assistant.prepare(row, user_id=world.bob_id, question="my tasks?")
    events = await _collect(assistant.stream(prepared))
    tool_end = next(event for event in events if event["type"] == "tool_end")
    payload = json.loads(tool_end["result"])
    assert [task["task_id"] for task in payload["tasks"]] == [bob_task.task_id]
    assert "result" not in payload["tasks"][0]
    assert payload["tasks"][0]["label"] == "Summarize record"

    hidden = _assistant_with_services(
        world,
        _FakeModel(
            [_tool_call("app_get_task", {"task_id": alice_task.task_id}, "t2"), _final("no")]
        ),
    )
    prepared = hidden.prepare(row, user_id=world.bob_id, question="read alice's task")
    events = await _collect(hidden.stream(prepared))
    tool_end = next(event for event in events if event["type"] == "tool_end")
    assert tool_end["status"] == "error"
    assert "Alice only" not in tool_end["result"]

    # The owner sees all tasks and reads the (clipped) result in detail.
    owner = _assistant_with_services(
        world,
        _FakeModel(
            [
                _tool_call("app_list_tasks", {"status": "succeeded"}, "t3"),
                _tool_call("app_get_task", {"task_id": alice_task.task_id}, "t4"),
                _final("done"),
            ]
        ),
    )
    prepared = owner.prepare(row, user_id=world.alice_id, question="what ran?")
    events = await _collect(owner.stream(prepared))
    tool_ends = [event for event in events if event["type"] == "tool_end"]
    listed = json.loads(tool_ends[0]["result"])
    assert [task["task_id"] for task in listed["tasks"]] == [alice_task.task_id]
    detail = json.loads(tool_ends[1]["result"])
    assert detail["result"]["summary"].startswith("Alice only")
    assert "truncated" in detail["result"]["summary"]
    assert detail["input"] == {}


async def test_stream_new_tools_report_unavailable_services(world: World) -> None:  # noqa: F811
    app_id = await _create(world)
    row = world.service.get(app_id)
    model = _FakeModel(
        [
            _tool_call("app_members", {}, "c1"),
            _tool_call("app_list_tasks", {}, "c2"),
            _final("ok"),
        ]
    )
    assistant = _assistant(world, model)
    prepared = assistant.prepare(row, user_id=world.alice_id, question="members and tasks?")
    events = await _collect(assistant.stream(prepared))
    tool_ends = [event for event in events if event["type"] == "tool_end"]
    assert [json.loads(event["result"])["error"] for event in tool_ends] == [
        "member service unavailable",
        "task service unavailable",
    ]
