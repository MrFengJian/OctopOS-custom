"""Shared workspace helpers (not route handlers)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import MethodType
from typing import TYPE_CHECKING, Any, cast

from octop_harness.backends.workspace import BackendWorkspace

from octop.api.common.agent import require_agent_owner_row, require_agent_row
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.utils.read_content import coerce_read_content

if TYPE_CHECKING:
    from octop_harness import HarnessAgent

__all__ = [
    "coerce_read_content",
    "file_info_to_dict",
    "reanchor_entry_path",
    "require_agent_owner_row",
    "require_agent_row",
    "require_agent_workspace",
    "require_running_agent",
    "require_running_workspace",
    "workspace_api_path",
    "workspace_write_guard",
]


def require_running_agent(server: Any, agent_id: str) -> HarnessAgent:
    """Return the live harness agent or raise not-running / not-found errors."""
    assert server.app_runtime is not None
    return cast("HarnessAgent", server.app_runtime.agent_registry.get_agent(agent_id))


@asynccontextmanager
async def workspace_write_guard(
    server: Any,
    agent_id: str,
    *,
    wait_seconds: float = 0.0,
) -> AsyncIterator[None]:
    """Serialize a workspace mutation with agent turns (HA agent turn lease)."""
    registry = getattr(getattr(server, "app_runtime", None), "agent_registry", None)
    lease_fn = getattr(registry, "workspace_write_lease", None)
    if isinstance(lease_fn, MethodType) and lease_fn.__self__ is registry:
        async with lease_fn(agent_id, wait_seconds=wait_seconds):
            yield
        return
    yield


async def require_running_workspace(
    agent_id: str,
    *,
    user: Any,
    as_user: int | None,
    server: Any,
    owner_only: bool = False,
) -> BackendWorkspace:
    """Auth-checked :class:`BackendWorkspace` for a running agent.

    PATCH /agents triggers a background ``arebuild_agent`` that briefly
    removes the live harness handle while the DB row still says ``running``.
    Workspace file I/O does not need the compiled graph, so during that
    window we fall back to :meth:`AgentManager.workspace_for_agent`.
    Stopped / failed agents still raise — the fallback is only for the
    rebuild gap, not a way to edit a stopped workspace through this helper.
    """
    checker = require_agent_owner_row if owner_only else require_agent_row
    row = checker(agent_id, user=user, as_user=as_user, server=server)
    try:
        return require_running_agent(server, agent_id).workspace
    except OctopError as exc:
        if exc.code is not ErrorCode.AGENT_NOT_RUNNING:
            raise
        state = str(getattr(row, "last_state", "") or "").strip().lower()
        if state != "running":
            raise
        assert server.app_runtime is not None
        fallback = server.app_runtime.agent_registry.workspace_for_agent(agent_id)
        if fallback is None:
            raise
        return cast("BackendWorkspace", fallback)


async def require_agent_workspace(
    agent_id: str,
    *,
    user: Any,
    server: Any,
    as_user: int | None = None,
    owner_only: bool = False,
) -> BackendWorkspace:
    """Auth-checked workspace even when the agent is stopped.

    Used for display files (e.g. expert avatar) that must work from the
    experts list without requiring a running harness handle, and for chat
    artifact preview/download after a team member has finished a turn.
    """
    checker = require_agent_owner_row if owner_only else require_agent_row
    checker(agent_id, user=user, as_user=as_user, server=server)
    assert server.app_runtime is not None
    workspace = server.app_runtime.agent_registry.workspace_for_agent(agent_id)
    if workspace is None:
        raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
    return cast("BackendWorkspace", workspace)


def workspace_api_path(raw: str) -> str:
    """Map dashboard ``/`` / ``/foo`` paths to workspace-relative fragments for I/O."""
    text = raw.strip().replace("\\", "/")
    if not text or text == "/":
        return "."
    return text.lstrip("/")


def reanchor_entry_path(entry_path: str, *, parent: str) -> str:
    """Anchor a single-level listing entry under *parent* (the requested dir).

    A directory listing only carries entry names, so the dashboard must get
    ``{requested}/{name}`` back — otherwise a backend that presents longer
    paths yields keys the workspace API cannot resolve on the next request.
    """
    name = entry_path.strip().replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    base = parent.strip().replace("\\", "/").rstrip("/")
    if base in ("", "."):
        return name
    return f"{base}/{name}" if name else base


def file_info_to_dict(info: Any) -> dict[str, Any]:
    """Coerce a ``FileInfo`` TypedDict into a JSON-friendly dict."""
    if isinstance(info, dict):
        path = info.get("path")
        is_dir = info.get("is_dir")
        size = info.get("size")
        modified_at = info.get("modified_at")
    else:
        path = getattr(info, "path", None)
        is_dir = getattr(info, "is_dir", None)
        size = getattr(info, "size", None)
        modified_at = getattr(info, "modified_at", None)
    out: dict[str, Any] = {"path": path}
    if is_dir is not None:
        out["is_dir"] = bool(is_dir)
    if size is not None:
        out["size"] = int(size)
    if modified_at is not None:
        out["modified_at"] = modified_at
    return out


_PREVIEW_PROTECTED_PREFIX = "_builtin_skills"


def normalize_preview_rel(raw: str) -> str:
    """Normalize a workspace-relative path for the HTML preview mount.

    Leading ``/`` is treated as workspace-relative (dashboard tree paths).
    Dot segments, dot-prefixed components (``.octop``, ``.env``, ``.git``),
    ``_builtin_skills`` and Windows drive/ADS colons are denied.
    """
    text = (raw or "").strip().replace("\\", "/")
    if not text:
        raise OctopError(ErrorCode.SLASH_BAD_ARGS, "preview path is required")
    if "\x00" in text:
        raise OctopError(ErrorCode.FORBIDDEN, "preview path contains NUL")
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == ".." or part.startswith(".") or part == _PREVIEW_PROTECTED_PREFIX or ":" in part:
            raise OctopError(ErrorCode.FORBIDDEN, f"path not allowed for preview: {raw!r}")
        parts.append(part)
    if not parts:
        raise OctopError(ErrorCode.SLASH_BAD_ARGS, "preview path must name a file or directory")
    return "/".join(parts)
