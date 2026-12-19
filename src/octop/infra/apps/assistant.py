"""Read-only data assistant for one light app.

The assistant is a restricted invocation of the app's owning agent: it answers
questions about the app's own tables using only three read-only tools
(``app_tables`` / ``app_query_rows`` / ``app_chart``) bound to that single app.
It never writes data, never sees other apps, and its permission is exactly the
caller's ``view`` permission on the app — enforced by the router before this
module runs.

Each model round is buffered before its text is emitted. Thinking (`<think>`
tags, reasoning blocks, provider reasoning kwargs) and tool calls are streamed
as their own events and persisted with the answer, so the dashboard shows the
same process after a reload; only the visible Q/A text is replayed to the model.
"""

from __future__ import annotations

import base64
import json
import logging
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Annotated, Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import Field

from octop.i18n import tr
from octop.infra.apps.access import ROLE_OWNER
from octop.infra.apps.charts import build_chart_spec
from octop.infra.apps.model_access import AppModelSource, resolve_app_model
from octop.infra.apps.models import MAIN_TABLE_KEY, MAX_ROW_READ
from octop.infra.apps.service import AppRecord, AppService
from octop.infra.apps.task_types import get_task_type
from octop.infra.db.repos.apps import (
    ASSISTANT_ROLE_ASSISTANT,
    ASSISTANT_ROLE_USER,
    LightAppRepo,
)
from octop.infra.db.repos.token_quota import TokenQuotaRepo
from octop.infra.errors import OctopError
from octop.infra.users.resource_policy import assert_token_quota_available
from octop.infra.users.token_quota import (
    release_token_quota,
    reservation_heartbeat,
    reserve_token_quota,
)
from octop.infra.utils.llm_text import llm_text_and_thinking
from octop.infra.utils.locale import Locale

if TYPE_CHECKING:
    from octop.infra.apps.members import AppMemberService
    from octop.infra.apps.tasks import AppTaskService
    from octop.infra.db.repos.app_tasks import AppTaskRow

logger = logging.getLogger(__name__)

MAX_ASSISTANT_ROUNDS = 8
"""Model rounds allowed per question before a final no-tool answer."""

ASSISTANT_CONTEXT_MESSAGES = 12
"""Persisted history messages replayed as context."""

MAX_QUESTION_LEN = 4000
MAX_ANSWER_LEN = 8000
MAX_THINKING_CHARS = 8000
MAX_TOOL_RESULT_CHARS = 4000
MAX_PROCESS_STEPS = 40
"""Persisted process caps: a runaway loop must not bloat one history row."""

MAX_TASK_LIST_LIMIT = 50
MAX_TASK_ERROR_CHARS = 500
MAX_TASK_RESULT_STRING_CHARS = 2000

# Chart specs are render-only metadata. They ride in the answer text behind an
# HTML comment so old databases need no schema migration; history strips them
# before replaying messages to the model or returning them to the dashboard.
_CHARTS_MARKER_RE = re.compile(r"\n\n<!--octop-charts:v1:(.*?)-->", re.DOTALL)
_CHARTS_MARKER_TEMPLATE = "\n\n<!--octop-charts:v1:{payload}-->"

# Thinking and tool-call steps follow the same no-migration rule as charts:
# they are ordered process metadata attached to the assistant content, and are
# stripped before the text is replayed to the model.
_META_MARKER_RE = re.compile(r"\n\n<!--octop-assistant-meta:v1:(.*?)-->", re.DOTALL)
_META_MARKER_TEMPLATE = "\n\n<!--octop-assistant-meta:v1:{payload}-->"


def _split_charts(content: str) -> tuple[str, list[dict[str, Any]]]:
    """Separate visible answer text from its persisted chart specs."""
    match = _CHARTS_MARKER_RE.search(content)
    if match is None:
        return content, []
    try:
        raw = base64.urlsafe_b64decode(match.group(1).encode("ascii")).decode("utf-8")
        parsed = json.loads(raw)
    except (ValueError, UnicodeError):
        parsed = []
    charts = [item for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []
    text = (content[: match.start()] + content[match.end() :]).rstrip()
    return text, charts


def _with_charts(answer: str, charts: list[dict[str, Any]]) -> str:
    if not charts:
        return answer
    raw = json.dumps(charts, ensure_ascii=False, separators=(",", ":"))
    payload = base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")
    return answer.rstrip() + _CHARTS_MARKER_TEMPLATE.format(payload=payload)


def _clip_text(text: str, limit: int) -> str:
    """Keep persisted process metadata readable without unbounded row growth."""
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n… (truncated)"


def _split_meta(
    content: str,
) -> tuple[str, list[dict[str, Any]], list[dict[str, str]]]:
    """Separate visible answer text from its persisted process metadata."""
    match = _META_MARKER_RE.search(content)
    if match is None:
        return content, [], []
    try:
        raw = base64.urlsafe_b64decode(match.group(1).encode("ascii")).decode("utf-8")
        parsed = json.loads(raw)
    except (ValueError, UnicodeError):
        parsed = {}
    process: list[dict[str, Any]] = []
    citations: list[dict[str, str]] = []
    if isinstance(parsed, dict):
        for step in parsed.get("process") or []:
            if isinstance(step, dict):
                process.append(step)
        for item in parsed.get("citations") or []:
            if not isinstance(item, dict):
                continue
            table = str(item.get("table") or "")
            row_id = str(item.get("row_id") or "")
            if table and row_id:
                citations.append({"table": table, "row_id": row_id})
    text = (content[: match.start()] + content[match.end() :]).rstrip()
    return text, process, citations


def _with_meta(
    answer: str,
    process: list[dict[str, Any]],
    citations: list[dict[str, str]],
) -> str:
    if not process and not citations:
        return answer
    payload = {"process": process, "citations": citations}
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    encoded = base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")
    return answer.rstrip() + _META_MARKER_TEMPLATE.format(payload=encoded)


def _tool_status(result: str) -> str:
    """A tool error is reported to the model as a JSON ``{"error": …}``."""
    try:
        payload = json.loads(result)
    except (TypeError, ValueError):
        return "ok"
    if isinstance(payload, dict) and payload.get("error"):
        return "error"
    return "ok"


def _clip_value(value: Any, limit: int = MAX_TASK_RESULT_STRING_CHARS) -> Any:
    """Clip long strings inside task input/result payloads before showing them."""
    if isinstance(value, str):
        return _clip_text(value, limit)
    if isinstance(value, list):
        return [_clip_value(item, limit) for item in value]
    if isinstance(value, dict):
        return {str(key): _clip_value(item, limit) for key, item in value.items()}
    return value


def _task_view(task: AppTaskRow, *, detail: bool) -> dict[str, Any]:
    spec = get_task_type(task.task_type)
    view: dict[str, Any] = {
        "task_id": task.task_id,
        "task_type": task.task_type,
        "label": spec.label if spec is not None else task.task_type,
        "table": task.table_key,
        "row_id": task.row_id,
        "status": task.status,
        "actor_user_id": task.actor_user_id,
        "error": _clip_text(task.error, MAX_TASK_ERROR_CHARS) if task.error else "",
        "created_at": task.created_at,
        "started_at": task.started_at,
        "finished_at": task.finished_at,
    }
    if detail:
        view["input"] = _clip_value(task.input)
        view["result"] = _clip_value(task.result) if task.result is not None else None
    return view


def _thinking_step(text: str) -> dict[str, Any]:
    return {"kind": "thinking", "text": _clip_text(text.strip(), MAX_THINKING_CHARS)}


def _tool_step(
    *,
    call_id: str,
    name: str,
    arguments: dict[str, Any],
    result: str,
    status: str,
) -> dict[str, Any]:
    return {
        "kind": "tool",
        "call_id": call_id,
        "name": name,
        "arguments": arguments,
        "result": _clip_text(result, MAX_TOOL_RESULT_CHARS),
        "status": status,
    }


@dataclass(frozen=True)
class AssistantTurn:
    """One persisted assistant message."""

    role: str
    content: str
    created_at: int
    charts: tuple[dict[str, Any], ...] = ()
    process: tuple[dict[str, Any], ...] = ()
    citations: tuple[dict[str, str], ...] = ()


@dataclass(frozen=True)
class PreparedAsk:
    """Everything ``stream`` needs, resolved while the request can still fail."""

    row: AppRecord
    user_id: int
    question: str
    locale: Locale
    llm: Any
    model_ref: str


class AppAssistant:
    """Answers questions about one app's data with a read-only tool loop."""

    def __init__(
        self,
        *,
        service: AppService,
        app_repo: LightAppRepo,
        agents: AppModelSource,
        usage_repo: Any | None = None,
        policy_repo: Any | None = None,
        token_quota_repo: TokenQuotaRepo | None = None,
        member_service: AppMemberService | None = None,
        task_service: AppTaskService | None = None,
    ) -> None:
        self._service = service
        self._app_repo = app_repo
        self._agents = agents
        self._usage_repo = usage_repo
        self._policy_repo = policy_repo
        self._token_quota_repo = token_quota_repo
        self._member_service = member_service
        self._task_service = task_service

    def _check_owner_quota(self, row: AppRecord) -> None:
        """助手同样按创建者计费与限额（会话历史仍按调用者分区）。"""
        if self._policy_repo is None or self._usage_repo is None:
            return
        assert_token_quota_available(self._policy_repo, self._usage_repo, row.owner_user_id)

    # ----- history -----

    def history(self, row: AppRecord, user_id: int, *, limit: int = 50) -> list[AssistantTurn]:
        messages = self._app_repo.list_assistant_messages(row.app_id, user_id, limit=limit)
        turns: list[AssistantTurn] = []
        for item in messages:
            content, process, citations = _split_meta(item.content)
            content, charts = _split_charts(content)
            turns.append(
                AssistantTurn(
                    role=item.role,
                    content=content,
                    created_at=item.created_at,
                    charts=tuple(charts),
                    process=tuple(process),
                    citations=tuple(citations),
                )
            )
        return turns

    # ----- ask -----

    def prepare(
        self,
        row: AppRecord,
        *,
        user_id: int,
        question: str,
        locale: Locale = "zh",
    ) -> PreparedAsk:
        """Resolve model and validate inputs before streaming starts.

        Raises the owning agent's availability error (AGENT_NOT_RUNNING et al.)
        so the router can fail with a normal HTTP status instead of mid-stream.
        """
        clean_question = question.strip()[:MAX_QUESTION_LEN]
        llm, model_ref = resolve_app_model(self._agents, row.agent_id)
        return PreparedAsk(
            row=row,
            user_id=user_id,
            question=clean_question,
            locale=locale,
            llm=llm,
            model_ref=model_ref,
        )

    async def stream(self, prepared: PreparedAsk) -> AsyncIterator[dict[str, Any]]:
        """Yield thinking / tool_start / tool_end / token / chart / done / error."""
        row, user_id, question = prepared.row, prepared.user_id, prepared.question
        reservation = None
        try:
            self._check_owner_quota(row)
            reservation = await reserve_token_quota(
                self._token_quota_repo,
                user_id=row.owner_user_id,
                source="app_assistant",
            )
            async with reservation_heartbeat(
                self._token_quota_repo,
                reservation.reservation_id if reservation else None,
            ):
                messages = await self._messages_for(row, user_id, question, prepared.locale)
                charts: list[dict[str, Any]] = []
                process: list[dict[str, Any]] = []
                bound = prepared.llm.bind_tools(
                    self._build_tools(row, user_id, charts, prepared.locale)
                )

                def add_process(step: dict[str, Any]) -> dict[str, Any] | None:
                    if len(process) >= MAX_PROCESS_STEPS:
                        return None
                    process.append(step)
                    return step

                usage_in = usage_out = 0
                answer = ""
                citations: list[dict[str, str]] = []
                for rounds in range(1, MAX_ASSISTANT_ROUNDS + 1):
                    # Buffer the whole model turn: tool-call rounds often carry a
                    # short preamble that must not leak into the answer or history.
                    result = await bound.ainvoke(messages)
                    usage = getattr(result, "usage_metadata", None) or {}
                    usage_in += int(usage.get("input_tokens") or 0)
                    usage_out += int(usage.get("output_tokens") or 0)
                    text, thinking = llm_text_and_thinking(result)
                    text = text[:MAX_ANSWER_LEN]
                    if thinking:
                        thinking_step = add_process(_thinking_step(thinking))
                        if thinking_step is not None:
                            yield {"type": "thinking", "text": thinking_step["text"]}
                    tool_calls = list(getattr(result, "tool_calls", None) or [])
                    if not tool_calls:
                        answer = text
                        for piece in _slices(text):
                            yield {"type": "token", "text": piece}
                        yield {
                            "type": "done",
                            "rounds": rounds,
                            "input_tokens": usage_in,
                            "output_tokens": usage_out,
                            "citations": citations,
                            "charts": charts,
                        }
                        break
                    if text:
                        yield {"type": "token", "text": text}
                    messages.append(result)
                    for call in tool_calls:
                        call_id = str(call.get("id") or "")
                        tool_name = str(call.get("name") or "")
                        raw_args = call.get("args")
                        arguments = dict(raw_args) if isinstance(raw_args, dict) else {}
                        yield {
                            "type": "tool_start",
                            "call_id": call_id,
                            "name": tool_name,
                            "arguments": arguments,
                        }
                        chart_start = len(charts)
                        tool_result = await self._run_tool(
                            row, user_id, call, charts, prepared.locale
                        )
                        status = _tool_status(tool_result)
                        tool_step = add_process(
                            _tool_step(
                                call_id=call_id,
                                name=tool_name,
                                arguments=arguments,
                                result=tool_result,
                                status=status,
                            )
                        )
                        yield {
                            "type": "tool_end",
                            "call_id": call_id,
                            "name": tool_name,
                            "result": (
                                tool_step["result"]
                                if tool_step is not None
                                else _clip_text(tool_result, MAX_TOOL_RESULT_CHARS)
                            ),
                            "status": status,
                        }
                        # Emit each new chart as soon as its tool call completes.
                        for chart in charts[chart_start:]:
                            yield {"type": "chart", "chart": chart}
                        if tool_name == "app_query_rows":
                            try:
                                payload = json.loads(tool_result)
                            except ValueError:
                                payload = {}
                            if isinstance(payload, dict):
                                table = str(payload.get("table") or MAIN_TABLE_KEY)
                                for meta in payload.get("row_meta") or []:
                                    if not isinstance(meta, dict):
                                        continue
                                    row_id = str(meta.get("row_id") or "")
                                    if row_id and all(
                                        item["row_id"] != row_id for item in citations
                                    ):
                                        citations.append({"table": table, "row_id": row_id})
                        messages.append(ToolMessage(content=tool_result, tool_call_id=call_id))
                else:
                    # Tool budget exhausted. Ask for a final answer with tools
                    # unbound instead of discarding the data/charts already
                    # gathered; a hard error was the old, unhelpful behavior.
                    answer, final_thinking, final_in, final_out = await self._finalize_answer(
                        prepared.llm, messages, prepared.locale
                    )
                    usage_in += final_in
                    usage_out += final_out
                    if final_thinking:
                        thinking_step = add_process(_thinking_step(final_thinking))
                        if thinking_step is not None:
                            yield {"type": "thinking", "text": thinking_step["text"]}
                    if not answer and charts:
                        answer = tr(
                            "light_apps.assistant_round_limit_partial",
                            prepared.locale,
                        )
                    if answer:
                        for piece in _slices(answer):
                            yield {"type": "token", "text": piece}
                        yield {
                            "type": "done",
                            "rounds": MAX_ASSISTANT_ROUNDS,
                            "input_tokens": usage_in,
                            "output_tokens": usage_out,
                            "citations": citations,
                            "charts": charts,
                        }
                    else:
                        yield {
                            "type": "error",
                            "message": tr(
                                "light_apps.assistant_round_limit",
                                prepared.locale,
                            ),
                        }
                        return
                if answer or charts:
                    self._record(
                        row,
                        user_id,
                        question,
                        answer,
                        prepared.model_ref,
                        input_tokens=usage_in,
                        output_tokens=usage_out,
                        charts=charts,
                        process=process,
                        citations=citations,
                        reservation_id=reservation.reservation_id if reservation else None,
                    )
        except OctopError as exc:
            yield {"type": "error", "message": exc.localized_message(prepared.locale)}
        except Exception:
            logger.exception("app assistant failed app=%s", row.app_id)
            yield {"type": "error", "message": tr("light_apps.assistant_failed", prepared.locale)}
        finally:
            await release_token_quota(self._token_quota_repo, reservation)

    async def _finalize_answer(
        self,
        llm: Any,
        messages: list[Any],
        locale: Locale,
    ) -> tuple[str, str, int, int]:
        """One last model call with tools unbound after the tool budget runs out."""
        try:
            result = await llm.ainvoke(
                [
                    *messages,
                    HumanMessage(content=tr("light_apps.assistant_finalize_prompt", locale)),
                ]
            )
        except Exception:
            logger.warning("app assistant finalization failed", exc_info=True)
            return "", "", 0, 0
        usage = getattr(result, "usage_metadata", None) or {}
        text, thinking = llm_text_and_thinking(result)
        return (
            text[:MAX_ANSWER_LEN],
            thinking,
            int(usage.get("input_tokens") or 0),
            int(usage.get("output_tokens") or 0),
        )

    # ----- pieces -----

    async def _messages_for(
        self,
        row: AppRecord,
        user_id: int,
        question: str,
        locale: Locale,
    ) -> list[Any]:
        tables_view = await self._tables_view(row)
        role = (
            self._service.access_role(row, user_id, is_admin=self._service.is_admin(user_id))
            or "none"
        )
        caller = {"user_id": user_id, "role": role, "is_owner": role == ROLE_OWNER}
        messages: list[Any] = [
            SystemMessage(content=self._system_prompt(row, tables_view, locale, caller))
        ]
        for item in self.history(row, user_id, limit=ASSISTANT_CONTEXT_MESSAGES):
            if item.role == ASSISTANT_ROLE_USER:
                messages.append(HumanMessage(content=item.content))
            elif item.role == ASSISTANT_ROLE_ASSISTANT:
                messages.append(AIMessage(content=item.content))
        messages.append(HumanMessage(content=question))
        return messages

    async def _tables_view(self, row: AppRecord) -> list[dict[str, Any]]:
        view: list[dict[str, Any]] = []
        for table in self._service.list_tables(row):
            columns: list[dict[str, Any]] = []
            try:
                schema = await self._service.read_schema(row, table.table_key)
            except OctopError:
                pass
            else:
                columns = [
                    {
                        "name": col.name,
                        "label": col.label,
                        "type": col.type,
                        "required": col.required,
                        "values": list(col.values),
                    }
                    for col in schema.columns
                ]
            view.append(
                {
                    "table": table.table_key,
                    "label": table.label,
                    "row_count": table.row_count,
                    "columns": columns,
                }
            )
        return view

    def _system_prompt(
        self,
        row: AppRecord,
        tables: list[dict[str, Any]],
        locale: Locale,
        caller: dict[str, Any],
    ) -> str:
        return tr(
            "light_apps.assistant_system_prompt",
            locale,
            app_name=row.name,
            tables=json.dumps(tables, ensure_ascii=False, indent=1),
            caller=json.dumps(caller, ensure_ascii=False),
        )

    def _build_tools(
        self,
        row: AppRecord,
        user_id: int,
        charts: list[dict[str, Any]] | None = None,
        locale: Locale = "zh",
    ) -> list[StructuredTool]:
        service = self._service

        async def app_tables() -> str:
            return json.dumps(await self._tables_view(row), ensure_ascii=False)

        async def app_query_rows(
            table: Annotated[str, Field(description="Table key from app_tables.")] = MAIN_TABLE_KEY,
            filters: Annotated[
                dict[str, str] | None,
                Field(description="Optional equality filters keyed by column name."),
            ] = None,
            sort: Annotated[
                str | None,
                Field(
                    description=(
                        "Optional sort column; prefix with '-' for descending (e.g. '-created_at')."
                    )
                ),
            ] = None,
            limit: Annotated[int, Field(description="Rows to return (1-200).")] = 50,
            offset: Annotated[int, Field(description="Rows to skip, for paging.")] = 0,
        ) -> str:
            schema, rows, row_meta, total = await service.query_rows_detailed(
                row,
                table=table,
                filters=filters,
                sort=sort,
                limit=limit,
                offset=offset,
                redact_pii=True,
                viewer_user_id=user_id,
                include_all_rows=(service.is_admin(user_id) or user_id == row.owner_user_id),
            )
            return json.dumps(
                {
                    "table": table,
                    "columns": schema.to_dict()["columns"],
                    "rows": rows,
                    "row_meta": row_meta,
                    "total": total,
                    "limit": limit,
                    "offset": offset,
                },
                ensure_ascii=False,
            )

        async def app_chart(
            x: Annotated[
                str,
                Field(description="Category or date column used for the x axis."),
            ],
            chart_type: Annotated[
                str,
                Field(description=("Chart type: bar, line, pie, area, scatter or stacked_bar.")),
            ] = "bar",
            y: Annotated[
                str | list[str] | None,
                Field(
                    description=(
                        "1-3 numeric columns; a single name or a list. Scatter "
                        "requires exactly one. Omit when agg=count."
                    )
                ),
            ] = None,
            agg: Annotated[
                str,
                Field(
                    description=("Aggregation: sum, avg, count, min or max; ignored by scatter.")
                ),
            ] = "sum",
            filters: Annotated[
                dict[str, str] | None,
                Field(description="Optional equality filters keyed by column name."),
            ] = None,
            title: Annotated[
                str | None,
                Field(description="Optional short chart title."),
            ] = None,
            limit: Annotated[
                int,
                Field(
                    description=(
                        "Maximum data points; 0 = auto (100 for scatter, 20 otherwise). "
                        "Scatter accepts up to 200, other types up to 50."
                    )
                ),
            ] = 0,
            table: Annotated[
                str,
                Field(description="Table key from app_tables."),
            ] = MAIN_TABLE_KEY,
        ) -> str:
            schema, rows, _row_meta, total = await service.query_rows_detailed(
                row,
                table=table,
                filters=filters,
                limit=MAX_ROW_READ,
                offset=0,
                redact_pii=True,
                viewer_user_id=user_id,
                include_all_rows=(service.is_admin(user_id) or user_id == row.owner_user_id),
            )
            y_columns = [y] if isinstance(y, str) else y
            spec = build_chart_spec(
                schema,
                rows,
                chart_type=chart_type,
                x=x,
                y=y_columns,
                agg=agg,
                title=title,
                limit=limit,
                locale=locale,
            )
            spec["sampled"] = total > len(rows)
            spec["sample_size"] = len(rows)
            spec["matched_rows"] = total
            if charts is not None and spec not in charts:
                charts.append(spec)
            return json.dumps(
                {
                    "ok": True,
                    "type": spec["type"],
                    "title": spec["title"],
                    "points": len(spec["data"]),
                    "matched_rows": total,
                    "sampled": spec["sampled"],
                    "truncated": spec["truncated"],
                },
                ensure_ascii=False,
            )

        async def app_members() -> str:
            member_service = self._member_service
            if member_service is None:
                return json.dumps({"error": "member service unavailable"}, ensure_ascii=False)
            role = service.access_role(row, user_id, is_admin=service.is_admin(user_id))
            if role != ROLE_OWNER and not service.is_agent_owner(row.agent_id, user_id):
                return json.dumps(
                    {
                        "error": (
                            "permission denied: only the app owner, admin or agent owner "
                            "can list app members"
                        )
                    },
                    ensure_ascii=False,
                )
            members = [asdict(item) for item in member_service.list_members(row)]
            return json.dumps(
                {
                    "owner_user_id": row.owner_user_id,
                    "members": members,
                    "total": len(members),
                },
                ensure_ascii=False,
            )

        async def app_list_tasks(
            status: Annotated[
                str | None,
                Field(
                    description=(
                        "Optional status filter: queued, running, succeeded, failed or cancelled."
                    )
                ),
            ] = None,
            limit: Annotated[int, Field(description="Tasks to return (1-50).")] = 20,
            offset: Annotated[int, Field(description="Tasks to skip, for paging.")] = 0,
        ) -> str:
            task_service = self._task_service
            if task_service is None:
                return json.dumps({"error": "task service unavailable"}, ensure_ascii=False)
            capped = max(1, min(int(limit), MAX_TASK_LIST_LIMIT))
            tasks = task_service.list(
                row,
                user_id=user_id,
                status=status,
                limit=capped,
                offset=offset,
            )
            return json.dumps(
                {
                    "tasks": [_task_view(task, detail=False) for task in tasks],
                    "limit": capped,
                    "offset": max(0, int(offset)),
                },
                ensure_ascii=False,
            )

        async def app_get_task(
            task_id: Annotated[str, Field(description="Task id from app_list_tasks.")],
        ) -> str:
            task_service = self._task_service
            if task_service is None:
                return json.dumps({"error": "task service unavailable"}, ensure_ascii=False)
            task = task_service.get(row, task_id, user_id=user_id)
            return json.dumps(_task_view(task, detail=True), ensure_ascii=False)

        return [
            StructuredTool.from_function(
                coroutine=app_tables,
                name="app_tables",
                description=(
                    "List the tables of this app with their columns, types and row counts. "
                    "Call it first to see what data exists."
                ),
            ),
            StructuredTool.from_function(
                coroutine=app_query_rows,
                name="app_query_rows",
                description=(
                    "Read rows of one app table, optionally filtered by exact column values. "
                    "Values compare case-insensitively; use paging for long tables."
                ),
            ),
            StructuredTool.from_function(
                coroutine=app_chart,
                name="app_chart",
                description=(
                    "Draw a chart from this app's real rows. Use it whenever the user asks "
                    "for a chart, trend, distribution, correlation or composition. The "
                    "backend aggregates the data; never invent series values. Types: bar, "
                    "line, pie, area, scatter (x + exactly one numeric y), stacked_bar "
                    "(2-3 numeric y columns). After the chart is shown, give a one-sentence "
                    "takeaway instead of repeating the raw numbers."
                ),
            ),
            StructuredTool.from_function(
                coroutine=app_members,
                name="app_members",
                description=(
                    "List the members of this app (owner, collaborators and guests) with "
                    "their roles and status. Only the app owner, admin or agent owner can "
                    "read it; other callers get a permission error. Use only when the user "
                    "asks about members, roles, permissions or access."
                ),
            ),
            StructuredTool.from_function(
                coroutine=app_list_tasks,
                name="app_list_tasks",
                description=(
                    "List recent AI tasks of this app (status, task type, target row and "
                    "error summary; newest first). Use only when the user asks about AI "
                    "tasks. Call app_get_task for a task's result."
                ),
            ),
            StructuredTool.from_function(
                coroutine=app_get_task,
                name="app_get_task",
                description=(
                    "Read one AI task's input, result and error. Pass a task_id returned by "
                    "app_list_tasks."
                ),
            ),
        ]

    async def _run_tool(
        self,
        row: AppRecord,
        user_id: int,
        call: Mapping[str, Any],
        charts: list[dict[str, Any]] | None = None,
        locale: Locale = "zh",
    ) -> str:
        tool_map = {tool.name: tool for tool in self._build_tools(row, user_id, charts, locale)}
        name = str(call.get("name") or "")
        tool = tool_map.get(name)
        if tool is None:
            return json.dumps({"error": f"unknown tool: {name}"}, ensure_ascii=False)
        try:
            return str(await tool.ainvoke(dict(call.get("args") or {})))
        except Exception as exc:
            # Feed the failure back to the model; it can retry with fixed args.
            return json.dumps({"error": str(exc)}, ensure_ascii=False)

    def _record(
        self,
        row: AppRecord,
        user_id: int,
        question: str,
        answer: str,
        model_ref: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        model_calls: int = 1,
        charts: list[dict[str, Any]] | None = None,
        process: list[dict[str, Any]] | None = None,
        citations: list[dict[str, str]] | None = None,
        reservation_id: str | None = None,
    ) -> None:
        self._app_repo.add_assistant_message(
            row.app_id, user_id, role=ASSISTANT_ROLE_USER, content=question
        )
        self._app_repo.add_assistant_message(
            row.app_id,
            user_id,
            role=ASSISTANT_ROLE_ASSISTANT,
            content=_with_meta(
                _with_charts(answer, charts or []),
                process or [],
                citations or [],
            ),
        )
        if self._usage_repo is None:
            return
        from octop.infra.gateway.process.usage_record import record_turn_usage  # noqa: PLC0415

        record_turn_usage(
            self._usage_repo,
            agent_id=row.agent_id,
            # 归属创建者（对话历史仍按调用者分区）
            user_id=row.owner_user_id,
            thread_id="",
            usage={
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "model_calls": max(1, int(model_calls)),
                "model": model_ref,
            },
            source="app_assistant",
            model_ref=model_ref,
            reservation_id=reservation_id,
        )


def _slices(text: str, size: int = 80) -> list[str]:
    """Split a finished answer into chunk-sized pieces for token-style SSE."""
    if not text:
        return []
    if len(text) <= size:
        return [text]
    return [text[i : i + size] for i in range(0, len(text), size)]
