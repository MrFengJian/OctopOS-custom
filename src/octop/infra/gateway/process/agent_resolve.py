"""Resolve per-agent harness workspace handles for gateway I/O."""

from __future__ import annotations

import logging
from functools import partial
from types import MethodType
from typing import TYPE_CHECKING, Any

from octop_harness.backends.workspace import BackendWorkspace

from octop.infra.gateway.media.ingress import AgentBackedMediaBackend

if TYPE_CHECKING:
    from octop.infra.agents.manager import AgentManager

logger = logging.getLogger(__name__)


def harness_workspace_for_agent(
    agent_manager: AgentManager,
    agent_id: str,
) -> BackendWorkspace | None:
    """``agent.workspace`` for Dashboard tool media and IM stream projection."""
    try:
        return agent_manager.get_agent(agent_id).workspace
    except Exception:
        logger.debug("harness workspace unavailable for agent %s", agent_id, exc_info=True)
        return None


def media_backend_for_agent(
    agent_manager: AgentManager,
    agent_id: str,
) -> AgentBackedMediaBackend | None:
    """octop-gateway ``MediaBackend`` adapter for IM channel ingress."""
    workspace = harness_workspace_for_agent(agent_manager, agent_id)
    if workspace is None:
        return None
    config = agent_manager.octop_config
    max_bytes = int(config.max_upload_bytes)
    lease_fn: Any = getattr(agent_manager, "workspace_write_lease", None)
    write_guard = (
        partial(lease_fn, agent_id, wait_seconds=5.0)
        if isinstance(lease_fn, MethodType) and lease_fn.__self__ is agent_manager
        else None
    )
    return AgentBackedMediaBackend(workspace, max_bytes=max_bytes, write_guard=write_guard)
