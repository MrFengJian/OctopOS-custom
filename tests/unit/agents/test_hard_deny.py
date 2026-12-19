"""Hard-deny middleware: protected shell paths are refused outright."""

from __future__ import annotations

from types import SimpleNamespace

from langchain_core.messages import ToolMessage

from octop.infra.agents.middleware.hard_deny import HardDenyMiddleware


def _request(name: str, args: dict[str, object]) -> SimpleNamespace:
    return SimpleNamespace(tool_call={"name": name, "args": args, "id": "call-1"})


def _handler(request: SimpleNamespace) -> ToolMessage:
    return ToolMessage(content="ran", tool_call_id="call-1")


def test_blocks_commands_touching_protected_paths() -> None:
    middleware = HardDenyMiddleware(fragments=("conversation_history", "/opt/platform"))
    blocked = middleware.wrap_tool_call(
        _request(
            "execute",
            {"command": ("cat /Users/a/.octop/agents/x/.octop/conversation_history/session_1.md")},
        ),
        _handler,
    )
    assert isinstance(blocked, ToolMessage)
    assert blocked.status == "error"
    assert "conversation_history" in blocked.content

    blocked = middleware.wrap_tool_call(
        _request("execute", {"command": "grep -r foo /opt/platform/src"}), _handler
    )
    assert isinstance(blocked, ToolMessage)
    assert blocked.status == "error"


def test_blocks_file_tools_touching_protected_paths() -> None:
    middleware = HardDenyMiddleware(fragments=("conversation_history",))
    blocked = middleware.wrap_tool_call(
        _request(
            "read_file",
            {"file_path": ("/Users/a/.octop/agents/x/.octop/conversation_history/session_1.md")},
        ),
        _handler,
    )
    assert isinstance(blocked, ToolMessage)
    assert blocked.status == "error"


def test_allows_other_commands_and_workspace_files() -> None:
    middleware = HardDenyMiddleware(fragments=("conversation_history",))
    allowed = middleware.wrap_tool_call(
        _request("execute", {"command": "ls apps && npm test"}), _handler
    )
    assert allowed.content == "ran"

    allowed = middleware.wrap_tool_call(
        _request("read_file", {"file_path": "apps/app_1/app.html"}), _handler
    )
    assert allowed.content == "ran"
