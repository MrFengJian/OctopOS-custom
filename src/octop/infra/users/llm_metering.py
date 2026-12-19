"""Metering helpers for auxiliary / non-agent LLM calls.

All LLM egress in Octop records normalized usage into ``usage_log`` and
reserves against the owning user's token quota when a quota policy exists.
Agent turns use the streaming ``UsageTracker`` path; one-shot helpers
(text assist, commit messages, OCR, graph extraction, team decisions, ...)
use :class:`LlmMeteringContext` and the helpers below.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any

from octop.infra.db.repos.token_quota import TokenQuotaReservation
from octop.infra.users.token_quota import (
    release_token_quota,
    reservation_heartbeat,
    reserve_token_quota,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LlmMeteringContext:
    """Billing/quota attribution for one auxiliary LLM call."""

    usage_repo: Any | None = None
    token_quota_repo: Any | None = None
    agent_id: str = ""
    user_id: int = 0
    thread_id: str = ""
    source: str = ""
    app_id: str = ""
    task_id: str = ""
    team_id: str | None = None
    runtime_repo: Any | None = None
    agent_name: str = ""
    username: str = ""


def _service_attr(services: Any, name: str) -> Any | None:
    value = getattr(services, name, None)
    if value is not None:
        return value
    repos = getattr(services, "repos", None)
    if repos is not None:
        return getattr(repos, name, None)
    return None


def metering_context_for_services(
    services: Any,
    *,
    source: str,
    user_id: int = 0,
    agent_id: str = "",
    thread_id: str = "",
    app_id: str = "",
    task_id: str = "",
    team_id: str | None = None,
) -> LlmMeteringContext:
    """Build a metering context from a server / SharedServices-like object."""
    repos = getattr(services, "repos", services)
    return LlmMeteringContext(
        usage_repo=_service_attr(services, "usage_repo"),
        token_quota_repo=_service_attr(services, "token_quota_repo"),
        agent_id=str(agent_id or ""),
        user_id=int(user_id or 0),
        thread_id=str(thread_id or ""),
        source=str(source or ""),
        app_id=str(app_id or ""),
        task_id=str(task_id or ""),
        team_id=team_id,
        runtime_repo=_service_attr(repos, "team_runtime_repo"),
    )


_CTX: ContextVar[LlmMeteringContext | None] = ContextVar(
    "octop_llm_metering_context",
    default=None,
)


@contextmanager
def llm_metering_scope(context: LlmMeteringContext | None) -> Iterator[None]:
    """Bind *context* for synchronous call trees (including executor threads)."""
    token: Token[LlmMeteringContext | None] = _CTX.set(context)
    try:
        yield
    finally:
        _CTX.reset(token)


def current_llm_metering_context() -> LlmMeteringContext | None:
    return _CTX.get()


def usage_from_response(response: Any) -> dict[str, Any] | None:
    from octop.infra.gateway.process.usage_record import usage_from_message  # noqa: PLC0415

    return usage_from_message(response)


def record_metered_response(
    context: LlmMeteringContext | None,
    response: Any,
    *,
    model_ref: str | None = None,
    reservation_id: str | None = None,
) -> bool:
    """Record one model response's usage; returns True when usage was recorded."""
    if context is None or context.usage_repo is None:
        return False
    usage = usage_from_response(response)
    if usage is None:
        return False
    if not usage.get("model") and model_ref:
        usage["model"] = model_ref
    from octop.infra.gateway.process.usage_record import record_turn_usage  # noqa: PLC0415

    record_turn_usage(
        context.usage_repo,
        agent_id=context.agent_id,
        user_id=context.user_id,
        thread_id=context.thread_id,
        usage=usage,
        source=context.source,
        model_ref=model_ref,
        agent_name=context.agent_name,
        username=context.username,
        team_id=context.team_id,
        runtime_repo=context.runtime_repo,
        reservation_id=reservation_id,
        app_id=context.app_id,
        task_id=context.task_id,
    )
    return True


@asynccontextmanager
async def metered_llm_call_async(
    context: LlmMeteringContext | None,
    *,
    tokens: int | None = None,
) -> AsyncIterator[TokenQuotaReservation | None]:
    """Reserve user quota for one async auxiliary LLM call and renew while active."""
    repo = context.token_quota_repo if context is not None else None
    user_id = context.user_id if context is not None else 0
    source = context.source if context is not None else ""
    reservation: TokenQuotaReservation | None = None
    if repo is not None and user_id > 0:
        reservation = await reserve_token_quota(
            repo,
            user_id=user_id,
            tokens=tokens,
            source=source,
        )
    try:
        async with reservation_heartbeat(
            repo,
            reservation.reservation_id if reservation else None,
        ):
            yield reservation
    finally:
        await release_token_quota(repo, reservation)


@contextmanager
def metered_llm_call_sync(
    context: LlmMeteringContext | None,
    *,
    tokens: int | None = None,
) -> Iterator[TokenQuotaReservation | None]:
    """Reserve user quota for one synchronous auxiliary LLM call."""
    repo = context.token_quota_repo if context is not None else None
    user_id = context.user_id if context is not None else 0
    source = context.source if context is not None else ""
    reservation: TokenQuotaReservation | None = None
    if repo is not None and user_id > 0:
        reservation = repo.reserve(
            user_id=user_id,
            tokens=tokens,
            source=source,
        )
    try:
        yield reservation
    finally:
        if reservation is not None and repo is not None:
            try:
                repo.release(reservation.reservation_id)
            except Exception:
                logger.warning(
                    "failed releasing auxiliary quota reservation=%s",
                    reservation.reservation_id,
                    exc_info=True,
                )


def invoke_metered_sync(
    model: Any,
    messages: list[Any],
    *,
    context: LlmMeteringContext | None = None,
    model_ref: str | None = None,
    tokens: int | None = None,
) -> Any:
    """Invoke a sync chat model once with quota reservation and usage recording."""
    ctx = context if context is not None else current_llm_metering_context()
    with metered_llm_call_sync(ctx, tokens=tokens) as reservation:
        response = model.invoke(messages)
        record_metered_response(
            ctx,
            response,
            model_ref=model_ref,
            reservation_id=reservation.reservation_id if reservation else None,
        )
        return response


__all__ = [
    "LlmMeteringContext",
    "current_llm_metering_context",
    "invoke_metered_sync",
    "llm_metering_scope",
    "metered_llm_call_async",
    "metered_llm_call_sync",
    "metering_context_for_services",
    "record_metered_response",
    "usage_from_response",
]
