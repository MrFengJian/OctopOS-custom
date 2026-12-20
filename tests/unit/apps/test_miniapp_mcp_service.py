"""Unit tests for external MiniApp MCP error handling."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from octop.infra.agents.tool_scope import current_tool_context
from octop.infra.apps.tools import _err
from octop.infra.miniapp_mcp.service import MiniappMcpService


class _FakeTool:
    def __init__(self, *, result: str | None = None, exc: Exception | None = None) -> None:
        self._result = result
        self._exc = exc

    async def ainvoke(self, arguments: dict[str, Any]) -> str:
        del arguments
        if self._exc is not None:
            raise self._exc
        assert self._result is not None
        return self._result


async def test_invoke_hides_unexpected_exception_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = MiniappMcpService(server=SimpleNamespace())
    tool = _FakeTool(exc=RuntimeError("sqlite3.OperationalError: secret /tmp/db"))
    monkeypatch.setattr(service, "_tool", lambda name: tool)

    data, is_error = await service._invoke("app_read_data", {}, agent_id="ag", user_id=1)

    assert is_error is True
    assert data == {"error": "internal error", "code": "INTERNAL_ERROR"}
    assert "secret" not in json.dumps(data)


async def test_invoke_reports_invalid_arguments_without_raw_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = MiniappMcpService(server=SimpleNamespace())
    tool = _FakeTool(exc=ValueError("secret validation detail"))
    monkeypatch.setattr(service, "_tool", lambda name: tool)

    data, is_error = await service._invoke("app_read_data", {}, agent_id="ag", user_id=1)

    assert is_error is True
    assert data == {"error": "invalid tool arguments", "code": "INVALID_ARGUMENTS"}
    assert "secret" not in json.dumps(data)


async def test_invoke_strips_permission_card_from_mcp_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = MiniappMcpService(server=SimpleNamespace())
    raw = json.dumps(
        {
            "octop_ui": {"renderer": "app_permission_card", "version": 1},
            "data": {
                "acting_user": "alice",
                "agent_owner": "bob",
                "code": "APP_PERMISSION_DENIED",
                "message": "denied",
            },
            "error": "this user has no 'edit_data' permission on MiniApp app_1",
        }
    )
    monkeypatch.setattr(service, "_tool", lambda name: _FakeTool(result=raw))

    data, is_error = await service._invoke("app_read_data", {}, agent_id="ag", user_id=1)

    assert is_error is True
    assert data == {
        "error": "this user has no 'edit_data' permission on MiniApp app_1",
        "code": "APP_PERMISSION_DENIED",
    }
    assert "alice" not in json.dumps(data)
    assert "octop_ui" not in data


async def test_get_html_hides_raw_read_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Service:
        async def read_html(self, row: Any, *, validate: bool = False) -> str:
            del row, validate
            raise OSError("secret /root/workspace/html")

    row = SimpleNamespace(app_id="app_1")
    service = MiniappMcpService(server=SimpleNamespace())
    monkeypatch.setattr(
        service,
        "_authorized_row",
        lambda user, app_id, action: (_Service(), (row, None)),
    )

    data, is_error = await service._get_html(SimpleNamespace(id=1), {"app_id": "app_1"})

    assert is_error is True
    assert data == {
        "error": "failed to read MiniApp HTML",
        "code": "MINIAPP_HTML_READ_FAILED",
    }
    assert "secret" not in json.dumps(data)


async def test_get_reports_schema_read_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Service:
        def list_tables(self, row: Any) -> list[Any]:
            del row
            return [SimpleNamespace(table_key="main", member_visible=True)]

        async def read_schema(self, row: Any, table_key: str) -> Any:
            del row, table_key
            raise RuntimeError("secret schema store error")

    row = SimpleNamespace(app_id="app_1")
    decision = SimpleNamespace(role="owner")
    service = MiniappMcpService(server=SimpleNamespace())
    monkeypatch.setattr(
        service,
        "_authorized_row",
        lambda user, app_id, action: (_Service(), (row, decision)),
    )

    data, is_error = await service._get(SimpleNamespace(id=1), {"app_id": "app_1"})

    assert is_error is True
    assert data == {
        "error": "failed to read schema for table 'main'",
        "code": "MINIAPP_SCHEMA_READ_FAILED",
    }
    assert "secret" not in json.dumps(data)


def test_app_tool_err_hides_unexpected_exception_details() -> None:
    unexpected = json.loads(_err(RuntimeError("secret sqlite path")))
    assert unexpected == {"error": "internal error"}
    assert json.loads(_err(ValueError("unknown table: 'x'"))) == {"error": "unknown table: 'x'"}


async def test_invoke_binds_app_access_authorized_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, bool] = {}

    class _ScopeTool:
        async def ainvoke(self, arguments: dict[str, Any]) -> str:
            del arguments
            scope = current_tool_context()
            seen["app_access_authorized"] = bool(scope and scope.app_access_authorized)
            return json.dumps({"ok": True})

    service = MiniappMcpService(server=SimpleNamespace())
    monkeypatch.setattr(service, "_tool", lambda name: _ScopeTool())

    await service._invoke("app_read_data", {}, agent_id="ag", user_id=1, app_access_authorized=True)

    assert seen == {"app_access_authorized": True}
