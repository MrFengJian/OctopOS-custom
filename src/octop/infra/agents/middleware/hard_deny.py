"""Hard-deny shell commands that touch the platform source or other chats.

Filesystem rules only cover the built-in file tools; shell commands bypass
them. This middleware refuses those commands outright (no approval path)
because no legitimate agent task needs the platform checkout, installed
package code, or another conversation's transcript.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

from octop.infra.agents.security.protected_paths import protected_fragments

logger = logging.getLogger(__name__)

_SHELL_TOOLS = frozenset({"bash", "execute", "shell"})

# File tools get a direct fragment check as well: deepagents glob permissions
# do not let ``**`` cross dot-directories, so a rule alone cannot cover every
# workspace layout (e.g. ``~/.octop/agents/<id>/.octop/conversation_history``).
_FILE_TOOLS = frozenset(
    {"read_file", "write_file", "edit_file", "delete", "grep", "ls", "glob", "file_search"}
)
_PATH_KEYS = ("file_path", "path", "dir", "directory", "root")

_BLOCKED_MESSAGE = (
    "Blocked by security policy: this shell command references a protected path "
    "({fragment}). Platform source code and other conversations are off-limits to "
    "agent tools. If the user genuinely needs this information, ask them and let "
    "them run the command themselves."
)


def _tool_name(request: ToolCallRequest) -> str:
    return str(request.tool_call.get("name") or "").rsplit("/", 1)[-1]


class HardDenyMiddleware(AgentMiddleware[Any, Any]):
    """Block shell commands containing protected path fragments."""

    def __init__(self, *, fragments: tuple[str, ...] | None = None) -> None:
        super().__init__()
        self._fragments = fragments if fragments is not None else protected_fragments()

    def _match(self, text: str) -> str | None:
        for fragment in self._fragments:
            if fragment and fragment in text:
                return fragment
        return None

    def _blocked(self, request: ToolCallRequest) -> str | None:
        name = _tool_name(request)
        if name not in _SHELL_TOOLS and name not in _FILE_TOOLS:
            return None
        args = request.tool_call.get("args")
        if not isinstance(args, Mapping):
            return None
        if name in _SHELL_TOOLS:
            return self._match(str(args.get("command") or args.get("cmd") or ""))
        for key in _PATH_KEYS:
            value = args.get(key)
            values = value if isinstance(value, (list, tuple)) else (value,)
            for item in values:
                if isinstance(item, str):
                    fragment = self._match(item)
                    if fragment is not None:
                        return fragment
        return None

    def _deny(self, request: ToolCallRequest, fragment: str) -> ToolMessage:
        name = _tool_name(request)
        logger.warning("Hard-denied %s: command references %r", name, fragment)
        return ToolMessage(
            content=_BLOCKED_MESSAGE.format(fragment=fragment),
            tool_call_id=str(request.tool_call.get("id") or ""),
            name=name,
            status="error",
        )

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        fragment = self._blocked(request)
        if fragment is not None:
            return self._deny(request, fragment)
        return handler(request)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        fragment = self._blocked(request)
        if fragment is not None:
            return self._deny(request, fragment)
        return await handler(request)
