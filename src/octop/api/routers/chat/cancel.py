"""Route dashboard turn cancellation to the owning replica when possible."""

from __future__ import annotations

import inspect
from typing import Any


async def cancel_thread_turn_routed(
    server: Any,
    agent_id: str,
    thread_id: str,
) -> None:
    """Cancel locally and forward a command to the owner replica (HA)."""
    routed = getattr(server, "cancel_thread_turn", None)
    if inspect.iscoroutinefunction(routed):
        await routed(agent_id, thread_id)
        return
    # Lightweight test doubles / older servers: preserve the local cancel path.
    runtime = getattr(server, "app_runtime", None)
    registry = getattr(runtime, "agent_registry", None)
    if registry is not None:
        registry.cancel_stream(agent_id, thread_id)
    gateway = getattr(runtime, "gateway", None)
    executions = getattr(gateway, "session_executions", None)
    cancel = getattr(executions, "cancel", None)
    if callable(cancel):
        cancel(thread_id)


__all__ = ["cancel_thread_turn_routed"]
