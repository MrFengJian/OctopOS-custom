"""Dashboard HITL resume chunk generator shared by local and remote replicas."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Literal

from octop.i18n.domains.stream import format_stream_error
from octop.infra.gateway.hitl.coordinator import HitlChannelCoordinator, HitlStreamContext
from octop.infra.gateway.hitl.format import format_hitl_card, normalize_hitl_request
from octop.infra.gateway.hitl.store import HitlPendingRecord
from octop.infra.gateway.threads import ThreadRegistry
from octop.infra.utils.locale import normalize_locale


async def iter_dashboard_hitl_resume_chunks(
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
) -> AsyncIterator[dict[str, Any]]:
    """Run dashboard HITL resume and yield protocol chunks; persist follow-up ``hitl_required``.

    Follow-up interrupts during resume must land in the pending store so history
    reload / refresh can reinject the approval card (same as the initial turn).
    """
    if pending is not None and hitl_coordinator.try_handoff(pending.pending_id, decisions):
        yield {"type": "done", "cron_continuing": True}
        return
    rejected = any(isinstance(d, dict) and d.get("type") == "reject" for d in decisions)
    decision_status: Literal["approved", "rejected"] = "rejected" if rejected else "approved"
    if pending is not None and pending.resume_agent_id:
        from octop.i18n.domains.slash import tr as slash_tr  # noqa: PLC0415

        teams = getattr(processor, "teams", None)
        deliver = getattr(teams, "deliver_member_hitl", None) if teams is not None else None
        handed = hitl_coordinator.hand_member_pause(
            pending,
            decisions,
            deliver=deliver if callable(deliver) else None,
            rejected=rejected,
        )
        if handed:
            await processor.record_hitl_decision(
                thread_id=thread_id,
                record=pending,
                decisions=decisions,
                status=decision_status,
                policy=policy,
            )
            # The member job keeps streaming on the room socket. A normal
            # ``done`` makes the dashboard reload history immediately, which
            # drops the live member answer before fan-in has saved it.
            yield {"type": "done", "team_member_continuing": True}
            return
        yield {"type": "error", "message": slash_tr("hitl.expired", normalize_locale(locale))}
        return
    hitl_ctx = HitlStreamContext(
        thread_id=thread_id,
        agent_id=agent_id,
        user_id=user_id,
        session_key=session_key,
        channel_type=channel_type,
    )
    disconnected = False
    followup_pause = False
    followup_record: HitlPendingRecord | None = None
    im_origin = not ThreadRegistry.is_virtual_channel(channel_type)
    answer_parts: list[str] = []
    # Clear the in-memory pause before the (possibly long) resume stream so
    # history reload cannot reinject the same card while the turn continues.
    if pending is not None:
        hitl_coordinator.store.mark_resolved(
            pending.pending_id,
            decision_status,
        )
        await processor.record_hitl_decision(
            thread_id=thread_id,
            record=pending,
            decisions=decisions,
            status=decision_status,
            policy=policy,
        )
    try:
        async for chunk in processor.iter_hitl_resume_chunks(
            agent_id=agent_id,
            thread_id=thread_id,
            user_id=user_id,
            decisions=decisions,
        ):
            if not disconnected:
                disconnected = await is_disconnected()
            if isinstance(chunk, dict):
                ctype = chunk.get("type")
                if ctype == "tool_call_chunk":
                    # Text before a tool call is lead-in narration; only what
                    # follows the last tool call is the user-visible answer.
                    answer_parts.clear()
                elif ctype == "token":
                    content = chunk.get("content")
                    if isinstance(content, str) and content:
                        answer_parts.append(content)
                elif ctype == "hitl_required":
                    followup_pause = True
                    request_payload = chunk.get("request")
                    if isinstance(request_payload, dict):
                        request_payload = normalize_hitl_request(request_payload)
                        followup_record = hitl_coordinator.register_from_request(
                            request_payload, ctx=hitl_ctx
                        )
                        request_payload["pending_id"] = followup_record.pending_id
                        chunk["request"] = request_payload
            if not disconnected:
                yield chunk
        # A new approval card is still pending. Draining now would start a
        # turn that expires that card. Keep the queue until a resume finishes
        # without another pause. A plain ``done`` would also make the
        # dashboard flush locally queued messages and reload history.
        if followup_pause:
            if not disconnected:
                yield {"type": "done", "hitl_paused": True}
            if im_origin and followup_record is not None:
                loc = normalize_locale(locale)
                from octop.i18n.domains.slash import tr as slash_tr  # noqa: PLC0415

                await processor.deliver_resumed_reply_to_origin(
                    agent_id=agent_id,
                    session_key=session_key,
                    channel_type=channel_type,
                    text=(
                        f"{slash_tr('hitl.followup_pending', loc)}\n\n"
                        f"{format_hitl_card(followup_record.action_requests, pending_id=followup_record.pending_id, locale=loc)}"
                    ),
                )
            return
        if not disconnected:
            yield {"type": "done"}
        if im_origin:
            # The originating IM turn ended at the pause; send it the answer
            # the Dashboard client just received over SSE.
            await processor.deliver_resumed_reply_to_origin(
                agent_id=agent_id,
                session_key=session_key,
                channel_type=channel_type,
                text="".join(answer_parts),
            )
        # Steers parked across the HITL pause drain at this
        # boundary and continue through a normal WS turn — also when the SSE
        # client disconnected, because the resume itself completed here.
        from octop.infra.gateway.ws.ws_channel import resume_parked_steers  # noqa: PLC0415

        try:
            await resume_parked_steers(
                server,
                agent_id=agent_id,
                thread_id=thread_id,
                session_key=session_key,
                channel_type=channel_type,
                user_id=user_id,
            )
        except Exception:
            logging.getLogger(__name__).exception("steer resume drain failed thread=%s", thread_id)
    except Exception as exc:
        # Resume failed after we cleared the pause for reinject safety — do not
        # leave the record looking like a successful approve/reject.
        if pending is not None:
            hitl_coordinator.store.mark_resolved(pending.pending_id, "expired")
        if im_origin:
            from octop.i18n.domains.slash import tr as slash_tr  # noqa: PLC0415

            await processor.deliver_resumed_reply_to_origin(
                agent_id=agent_id,
                session_key=session_key,
                channel_type=channel_type,
                text=slash_tr(
                    "hitl.resume_failed",
                    normalize_locale(locale),
                    error=str(exc),
                ),
            )
        yield {"type": "error", "message": format_stream_error(exc, locale)}
