"""Dashboard chat helpers: polish prompt and HITL resume (SSE)."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from octop.api.common.agent import assert_agent_access
from octop.api.deps import current_user, get_server
from octop.api.routers.chat.models import HitlResumeBody, PolishBody
from octop.api.routers.chat.sse import format_sse
from octop.infra.agents.experts.catalog import (
    default_welcome_payload,
    display_task_examples_for_agent,
    parse_task_examples,
    read_workspace_manifest_data,
    welcome_payload_from_manifest_data,
    welcome_payload_has_content,
)
from octop.infra.agents.settings.profile import welcome_from_row
from octop.infra.agents.teams import is_team_agent
from octop.infra.agents.teams.welcome import team_host_welcome_payload
from octop.infra.gateway.hitl.coordinator import (
    HitlChannelCoordinator,
    decision_rejection_reason,
)
from octop.infra.gateway.hitl.store import HitlPendingRecord
from octop.infra.text_assist import (
    require_host_models,
    resolve_assist_model_for_user,
    run_text_assist,
)
from octop.infra.users.llm_metering import metering_context_for_services
from octop.infra.utils.locale import resolve_request_locale

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/agents/{agent_id}/chat/welcome", summary="Chat welcome quick cards")
async def get_chat_welcome(
    agent_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    """Welcome copy for the empty chat screen.

    Resolution order:
    1. Agent row ``welcome_message`` (instance-owned; set at create/edit).
    2. Agent workspace ``.octop/manifest.json`` (seeded at create; quick cards + fallback copy).
    3. Default quick cards (``general-assistant`` or a small built-in set).

    Team hosts keep the team intro and show members' own quick cards — the host
    is not turned into cards.
    """
    assert_agent_access(server, agent_id, user)
    assert server.app_runtime is not None
    registry = server.app_runtime.agent_registry
    catalog = server.expert_catalog
    row = registry.get_row(agent_id)
    if is_team_agent(row):
        team_payload = await team_host_welcome_payload(row, registry, catalog)
        return {**team_payload, "task_examples": None}

    workspace = registry.workspace_for_agent(agent_id)
    payload: dict[str, Any] | None = None
    parsed_examples = None
    if workspace is not None:
        manifest = await read_workspace_manifest_data(workspace)
        if manifest is not None:
            welcome = welcome_payload_from_manifest_data(manifest)
            if welcome_payload_has_content(welcome):
                payload = welcome
            parsed_examples = parse_task_examples(manifest)

    if payload is None:
        payload = default_welcome_payload(catalog)

    db_welcome = welcome_from_row(row) if row is not None else None
    if db_welcome is not None:
        payload = {**payload, "welcome_message": {"zh": db_welcome, "en": db_welcome}}
    task_examples = display_task_examples_for_agent(
        parsed=parsed_examples,
        catalog=catalog,
        row=row,
    )
    return {**payload, "task_examples": task_examples}


async def iter_dashboard_hitl_resume_sse(
    *,
    server: Any,
    processor: Any,
    hitl_coordinator: HitlChannelCoordinator,
    agent_id: str,
    thread_id: str,
    user_id: int,
    decisions: list[dict[str, Any]],
    pending: HitlPendingRecord | None,
    session_key: str,
    channel_type: str,
    locale: str,
    is_disconnected: Callable[[], Awaitable[bool]],
    policy: dict[str, Any] | None = None,
) -> AsyncIterator[str]:
    """Stream dashboard HITL resume chunks as SSE frames."""
    from octop.infra.gateway.hitl.dashboard_resume import (  # noqa: PLC0415
        iter_dashboard_hitl_resume_chunks,
    )

    async for chunk in iter_dashboard_hitl_resume_chunks(
        server=server,
        processor=processor,
        hitl_coordinator=hitl_coordinator,
        agent_id=agent_id,
        thread_id=thread_id,
        user_id=user_id,
        decisions=decisions,
        pending=pending,
        session_key=session_key,
        channel_type=channel_type,
        locale=locale,
        is_disconnected=is_disconnected,
        policy=policy,
    ):
        yield format_sse("chunk", chunk)


def _dashboard_hitl_stream_context(
    server: Any,
    *,
    agent_id: str,
    thread_id: str,
    user_id: int,
    pending: HitlPendingRecord | None,
) -> tuple[str, str]:
    if pending is not None:
        return pending.session_key, pending.channel_type
    row = server.app_runtime.gateway.thread_registry.get_thread(thread_id)
    if row is not None:
        return row.session_key, row.channel_type or "dashboard"
    return f"{agent_id}:dashboard:{user_id}:dm", "dashboard"


@router.post("/agents/{agent_id}/chat/hitl/resume", summary="Resume HITL approval (SSE)")
async def resume_hitl(
    agent_id: str,
    body: HitlResumeBody,
    request: Request,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> StreamingResponse:
    """Resume a paused human-in-the-loop tool approval and stream subsequent chunks."""
    if getattr(server, "is_draining", False) is True:
        raise HTTPException(status_code=503, detail="server draining for maintenance")
    from octop.api.routers.chat.history import _require_thread  # noqa: PLC0415

    thread_row = _require_thread(server, agent_id, body.thread_id, user, None)
    processor = server.app_runtime.gateway.processor
    hitl_coordinator = processor.hitl_coordinator
    requested_id = (body.pending_id or "").strip()
    pending = hitl_coordinator.store.resolve_pending_for_thread(
        body.thread_id,
        agent_id=agent_id,
        user_id=None if thread_row.contributed else user.id,
        pending_id=requested_id or None,
    )
    if requested_id and pending is None:
        from octop.i18n.domains.slash import tr as slash_tr  # noqa: PLC0415
        from octop.infra.utils.locale import normalize_locale  # noqa: PLC0415

        locale = normalize_locale(resolve_request_locale(request))

        async def missing() -> AsyncIterator[str]:
            yield format_sse(
                "chunk",
                {"type": "error", "message": slash_tr("hitl.expired", locale)},
            )

        return StreamingResponse(missing(), media_type="text/event-stream")
    if pending is not None:
        conflict = hitl_coordinator.store.owner_conflict(pending)
        if conflict is not None:
            from octop.i18n.domains.slash import tr as slash_tr  # noqa: PLC0415
            from octop.infra.utils.locale import normalize_locale  # noqa: PLC0415

            if conflict == "remote":
                reason = decision_rejection_reason(pending, body.decisions)
                if reason is not None:
                    raise HTTPException(status_code=400, detail=reason)
                from octop.infra.gateway.replica_command_bus import (  # noqa: PLC0415
                    CMD_HITL_RESUME,
                    ReplicaCommandBus,
                )

                bus = getattr(server, "command_bus", None)
                if isinstance(bus, ReplicaCommandBus) and pending.owner_instance_id:
                    policy = body.hitl_policy.model_dump() if body.hitl_policy is not None else None
                    if policy is not None and thread_row.user_id == user.id:
                        hitl_coordinator.session_policies.set(body.thread_id, policy)
                    session_key, channel_type = _dashboard_hitl_stream_context(
                        server,
                        agent_id=agent_id,
                        thread_id=body.thread_id,
                        user_id=user.id,
                        pending=pending,
                    )
                    command_id = await bus.enqueue(
                        CMD_HITL_RESUME,
                        pending.owner_instance_id,
                        {
                            "agent_id": agent_id,
                            "thread_id": body.thread_id,
                            "user_id": user.id,
                            "decisions": body.decisions,
                            "pending_id": pending.pending_id,
                            "session_key": session_key,
                            "channel_type": channel_type,
                            "locale": resolve_request_locale(request),
                            "contributed": bool(getattr(thread_row, "contributed", False)),
                            "policy": policy,
                        },
                    )

                    async def relay() -> AsyncIterator[str]:
                        async for chunk in bus.iter_events(
                            command_id,
                            timeout_seconds=300,
                        ):
                            yield format_sse("chunk", chunk)

                    return StreamingResponse(relay(), media_type="text/event-stream")
            if conflict != "remote":
                hitl_coordinator.store.mark_resolved(
                    pending.pending_id,
                    "interrupted" if conflict == "interrupted" else "expired",
                )
            locale = normalize_locale(resolve_request_locale(request))
            message = slash_tr(
                "hitl.owner_elsewhere" if conflict == "remote" else "hitl.expired",
                locale,
            )

            async def unavailable() -> AsyncIterator[str]:
                yield format_sse("chunk", {"type": "error", "message": message})

            return StreamingResponse(unavailable(), media_type="text/event-stream")
    session_key, channel_type = _dashboard_hitl_stream_context(
        server,
        agent_id=agent_id,
        thread_id=body.thread_id,
        user_id=user.id,
        pending=pending,
    )
    if pending is not None:
        reason = decision_rejection_reason(pending, body.decisions)
        if reason is not None:
            raise HTTPException(status_code=400, detail=reason)

    if body.hitl_policy is not None and thread_row.user_id == user.id:
        hitl_coordinator.session_policies.set(body.thread_id, body.hitl_policy.model_dump())

    async def gen() -> AsyncIterator[str]:
        async for frame in iter_dashboard_hitl_resume_sse(
            server=server,
            processor=processor,
            hitl_coordinator=hitl_coordinator,
            agent_id=agent_id,
            thread_id=body.thread_id,
            user_id=user.id,
            decisions=body.decisions,
            pending=pending,
            session_key=session_key,
            channel_type=channel_type,
            locale=resolve_request_locale(request),
            is_disconnected=request.is_disconnected,
            policy=(body.hitl_policy.model_dump() if body.hitl_policy is not None else None),
        ):
            yield frame

    return StreamingResponse(gen(), media_type="text/event-stream")


@router.post(
    "/agents/{agent_id}/chat/polish",
    summary="Polish prompt (compat)",
    deprecated=True,
)
async def polish_prompt(
    agent_id: str,
    body: PolishBody,
    request: Request,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, str]:
    """Compat alias for ``POST /api/text/assist`` with ``kind=chat.prompt``."""
    assert_agent_access(server, agent_id, user)
    runtime = getattr(server, "app_runtime", None)
    registry = getattr(runtime, "agent_registry", None)
    default_model = resolve_assist_model_for_user(
        registry,
        user_id=user.id,
        requested_model=body.default_model,
    )
    polished = await run_text_assist(
        models=require_host_models(server),
        kind="chat.prompt",
        text=body.text,
        locale=resolve_request_locale(request),
        default_model=default_model,
        metering=metering_context_for_services(
            getattr(server, "services", None),
            source="text_assist",
            user_id=user.id,
            agent_id=agent_id,
        ),
    )
    return {"text": polished}
