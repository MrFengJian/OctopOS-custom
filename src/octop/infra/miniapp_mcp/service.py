"""Domain service for the external MiniApp MCP gateway (``/api/mcp/miniapps``).

Most tools are thin facades over the existing ``app_*`` agent tools: a
``tool_scope`` around the call supplies the acting user and owning agent, so
validation, ACL checks and audit behave exactly like the built-in MiniApp
expert. Read-only listing/detail/html tools call ``AppService`` directly.
"""

from __future__ import annotations

import copy
import json
import logging
from dataclasses import asdict
from typing import Any

from octop.infra.agents.tool_scope import tool_scope
from octop.infra.apps.access import Action
from octop.infra.apps.service import AppService
from octop.infra.apps.tools import build_app_tools
from octop.infra.apps.wiring import build_app_service
from octop.infra.auth.portal_links import (
    PORTAL_REDIRECT,
    clamp_portal_ttl,
    create_portal_link,
)
from octop.infra.errors import OctopError

from .protocol import TOOL_SCOPES, TOOL_SPECS

MCP_SOURCE = "mcp/workbuddy"
logger = logging.getLogger(__name__)
# Internal app tool used for each MCP tool (miniapp_create is handled separately
# because it accepts an extra agent_id argument).
REUSED_TOOLS: dict[str, str] = {
    "miniapp_add_table": "app_add_table",
    "miniapp_add_columns": "app_update_schema",
    "miniapp_alter_schema": "app_alter_schema",
    "miniapp_write_html": "app_write_html",
    "miniapp_read_rows": "app_read_data",
    "miniapp_append_row": "app_append_row",
    "miniapp_update_row": "app_update_row",
    "miniapp_delete_row": "app_delete_row",
    "miniapp_set_capabilities": "app_set_capabilities",
    "miniapp_share_link": "app_share_link",
    "miniapp_delete": "app_delete",
}


class MiniappMcpService:
    def __init__(self, *, server: Any, origin: str = "") -> None:
        self._server = server
        self._origin = origin.rstrip("/")
        self._app_service: AppService | None = None
        self._tools: dict[str, Any] | None = None
        self._public_base_url = ""

    # ----- wiring ---------------------------------------------------------

    def _service(self) -> AppService:
        if self._app_service is None:
            runtime = self._server.app_runtime
            if runtime is None or self._server.services is None:
                raise RuntimeError("server runtime is not ready")
            configured = str(
                getattr(self._server.services.config, "public_base_url", "") or ""
            ).rstrip("/")
            # Fall back to the request origin so links work on a local instance
            # that has no ``public_base_url`` configured yet.
            self._public_base_url = configured or self._origin
            self._app_service = build_app_service(
                repos=self._server.services.repos,
                workspaces=runtime.agent_registry,
            )
            self._tools = {
                tool.name: tool
                for tool in build_app_tools(
                    self._app_service,
                    public_base_url=self._public_base_url,
                    repos=self._server.services.repos,
                )
            }
        return self._app_service

    def _tool(self, internal_name: str) -> Any:
        self._service()
        assert self._tools is not None
        tool = self._tools.get(internal_name)
        if tool is None:
            raise RuntimeError(f"app tool is not available: {internal_name}")
        return tool

    def _app_url(self, app_id: Any) -> str | None:
        app_id = str(app_id or "").strip()
        if not app_id or not self._public_base_url:
            return None
        return f"{self._public_base_url}/apps/{app_id}"

    # ----- tool definitions ----------------------------------------------

    def tool_definitions(self, *, scopes: set[str] | None = None) -> list[dict[str, Any]]:
        self._service()
        out: list[dict[str, Any]] = []
        for spec in TOOL_SPECS:
            if scopes is not None and spec["scope"] not in scopes:
                continue
            internal = spec.get("internal")
            if internal:
                schema = copy.deepcopy(self._tool(internal).args_schema.model_json_schema())
                extra_properties = spec.get("extra_properties")
                if extra_properties:
                    props = schema.setdefault("properties", {})
                    props.update(copy.deepcopy(extra_properties))
            else:
                schema = copy.deepcopy(spec["inputSchema"])
            schema.pop("title", None)
            out.append(
                {
                    "name": spec["name"],
                    "description": spec["description"],
                    "inputSchema": schema,
                    "annotations": spec["annotations"],
                }
            )
        return out

    # ----- tool calls -----------------------------------------------------

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, user: Any
    ) -> tuple[dict[str, Any], bool]:
        if TOOL_SCOPES.get(name) is None:
            return {"error": f"unknown tool: {name}"}, True
        if name == "miniapp_list":
            return await self._list(user, arguments)
        if name == "miniapp_list_agents":
            return self._list_agents(user), False
        if name == "miniapp_get":
            return await self._get(user, arguments)
        if name == "miniapp_get_html":
            return await self._get_html(user, arguments)
        if name == "miniapp_access_link":
            return await self._access_link(user, arguments)
        if name == "miniapp_apps_link":
            return self._apps_link(user, arguments)
        if name == "miniapp_create":
            return await self._create(user, arguments)
        internal = REUSED_TOOLS.get(name)
        if internal is None:
            return {"error": f"unknown tool: {name}"}, True
        return await self._call_reused(internal, arguments, user=user)

    async def _invoke(
        self,
        internal_name: str,
        arguments: dict[str, Any],
        *,
        agent_id: str,
        user_id: int,
        app_access_authorized: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        tool = self._tool(internal_name)
        try:
            with tool_scope(
                agent_id,
                user_id,
                source=MCP_SOURCE,
                app_access_authorized=app_access_authorized,
            ):
                raw = await tool.ainvoke(arguments)
        except ValueError:
            logger.warning(
                "miniapp MCP tool %s rejected invalid arguments user=%s agent=%s",
                internal_name,
                user_id,
                agent_id,
            )
            return {"error": "invalid tool arguments", "code": "INVALID_ARGUMENTS"}, True
        except Exception:
            logger.exception(
                "miniapp MCP tool %s failed user=%s agent=%s",
                internal_name,
                user_id,
                agent_id,
            )
            return {"error": "internal error", "code": "INTERNAL_ERROR"}, True
        if isinstance(raw, str):
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                return {"result": raw}, False
        elif isinstance(raw, dict):
            data = raw
        else:
            return {"result": raw}, False
        if not isinstance(data, dict):
            # MCP structuredContent must be a JSON object (e.g. app_share_link
            # returns a content-block list).
            return {"result": data}, False
        is_error = bool(data.get("error"))
        if is_error:
            return _public_tool_error(data), True
        return data, False

    async def _call_reused(
        self, internal_name: str, arguments: dict[str, Any], *, user: Any
    ) -> tuple[dict[str, Any], bool]:
        app_id = str(arguments.get("app_id") or "").strip()
        if not app_id:
            return {"error": "app_id is required"}, True
        service = self._service()
        try:
            row = service.get(app_id)
        except OctopError:
            return {"error": f"MiniApp not found: {app_id}"}, True
        data, is_error = await self._invoke(
            internal_name,
            arguments,
            agent_id=row.agent_id,
            user_id=user.id,
            app_access_authorized=True,
        )
        if not is_error and isinstance(data, dict):
            url = self._app_url(app_id)
            if url:
                data.setdefault("url", url)
        return data, is_error

    async def _create(self, user: Any, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        args = dict(arguments)
        requested_agent = str(args.pop("agent_id", "") or "").strip()
        service = self._service()
        if requested_agent:
            if not (user.is_admin or service.is_agent_accessible(requested_agent, user.id)):
                return {"error": f"agent is not accessible: {requested_agent}"}, True
            agent_id = requested_agent
        else:
            agent_id = self._default_agent_id(user)
            if not agent_id:
                return (
                    {
                        "error": (
                            "no OctopOS agent is available for this user; create an agent "
                            "or call miniapp_list_agents"
                        )
                    },
                    True,
                )
        data, is_error = await self._invoke("app_create", args, agent_id=agent_id, user_id=user.id)
        if not is_error and isinstance(data, dict):
            data["agent_id"] = agent_id
            url = self._app_url(data.get("app_id"))
            if url:
                data.setdefault("url", url)
        return data, is_error

    async def _access_link(
        self, user: Any, arguments: dict[str, Any]
    ) -> tuple[dict[str, Any], bool]:
        app_id = str(arguments.get("app_id") or "").strip()
        try:
            service, (row, _decision) = self._authorized_row(user, app_id, Action.VIEW_APP)
        except _ToolFailure as exc:
            return {"error": str(exc)}, True
        try:
            ttl = int(arguments.get("ttl_seconds") or 600)
        except (TypeError, ValueError):
            ttl = 600
        ttl = max(60, min(3600, ttl))
        if not self._public_base_url:
            return {"error": "public_base_url is not configured on this OctopOS instance"}, True
        token, expires_at = service.create_access_link(
            row, user_id=user.id, ttl_seconds=ttl, origin="miniapp_mcp"
        )
        url = f"{self._public_base_url}/login/app-access?code={token}"
        return (
            {
                "app_id": row.app_id,
                "name": row.name,
                "url": url,
                "expires_at": expires_at,
                "expires_in": ttl,
                "single_use": True,
                "permission": service.permission_for(
                    row, user.id, is_admin=service.is_admin(user.id)
                ),
                "note": (
                    "Open this link once in a browser to sign in as the current "
                    "OctopOS user and land on the MiniApp; do not forward it."
                ),
            },
            False,
        )

    def _apps_link(self, user: Any, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """One-time login link that signs the current user in and opens /apps/all."""
        self._service()
        if not self._public_base_url:
            return {"error": "public_base_url is not configured on this OctopOS instance"}, True
        ttl = clamp_portal_ttl(arguments.get("ttl_seconds"))
        try:
            code, expires_at = create_portal_link(
                self._server.services, user_id=user.id, ttl_seconds=ttl
            )
        except OctopError as exc:
            return {"error": str(exc)}, True
        url = f"{self._public_base_url}/login/app-access?code={code}&target=apps"
        return (
            {
                "url": url,
                "redirect": PORTAL_REDIRECT,
                "expires_at": expires_at,
                "expires_in": ttl,
                "single_use": True,
                "note": (
                    "Open this link once in a browser to sign in as the current "
                    "OctopOS user and land on the MiniApp list; do not forward it."
                ),
            },
            False,
        )

    # ----- custom read tools ---------------------------------------------

    async def _list(self, user: Any, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        del arguments
        service = self._service()
        views = await service.list_views_with_stats(user.id, is_admin=bool(user.is_admin))
        apps: list[dict[str, Any]] = []
        for view in views:
            item = asdict(view)
            item["capabilities"] = list(view.capabilities)
            item["has_html"] = view.has_html
            url = self._app_url(view.app_id)
            if url:
                item["url"] = url
            apps.append(item)
        return {"apps": apps, "count": len(apps)}, False

    def _accessible_agents(self, user: Any) -> list[Any]:
        runtime = self._server.app_runtime
        if runtime is None:
            return []
        registry = runtime.agent_registry
        service = self._service()
        rows = registry.list_rows()
        visible = [
            row
            for row in rows
            if user.is_admin or service.is_agent_accessible(row.agent_id, user.id)
        ]
        # Owned agents first (stable within each group).
        visible.sort(key=lambda row: 0 if getattr(row, "user_id", None) == user.id else 1)
        return visible

    def _default_agent_id(self, user: Any) -> str:
        for row in self._accessible_agents(user):
            if getattr(row, "user_id", None) == user.id:
                return str(row.agent_id)
        for row in self._accessible_agents(user):
            return str(row.agent_id)
        return ""

    def _list_agents(self, user: Any) -> dict[str, Any]:
        agents = [
            {
                "agent_id": row.agent_id,
                "name": row.name,
                "kind": getattr(row, "kind", "expert"),
                "owned": getattr(row, "user_id", None) == user.id,
                "shared": bool(getattr(row, "is_shared", 0)),
            }
            for row in self._accessible_agents(user)
        ]
        return {"agents": agents, "count": len(agents)}

    def _authorized_row(self, user: Any, app_id: str, action: Action) -> tuple[Any, Any]:
        service = self._service()
        try:
            row = service.get(app_id) if app_id else None
        except OctopError as exc:
            raise _ToolFailure(f"MiniApp not found: {app_id}") from exc
        if row is None:
            raise _ToolFailure(f"MiniApp not found: {app_id}")
        try:
            decision = service.authorize_actor(user.id, row, action)
        except OctopError as exc:
            raise _ToolFailure(str(exc)) from exc
        if not decision.allowed:
            raise _ToolFailure("this user has no permission on this MiniApp")
        return service, (row, decision)

    async def _get(self, user: Any, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        app_id = str(arguments.get("app_id") or "").strip()
        try:
            service, (row, decision) = self._authorized_row(user, app_id, Action.VIEW_APP)
        except _ToolFailure as exc:
            return {"error": str(exc)}, True
        tables: list[dict[str, Any]] = []
        for table in service.list_tables(row):
            if decision.role == "participate" and not table.member_visible:
                continue
            columns: list[Any] = []
            schema_version: int | None = None
            try:
                schema = await service.read_schema(row, table.table_key)
                columns = schema.to_dict()["columns"]
                schema_version = schema.version
            except Exception:
                logger.exception(
                    "miniapp_get schema read failed app=%s table=%s user=%s",
                    app_id,
                    table.table_key,
                    getattr(user, "id", None),
                )
                return (
                    {
                        "error": f"failed to read schema for table {table.table_key!r}",
                        "code": "MINIAPP_SCHEMA_READ_FAILED",
                    },
                    True,
                )
            tables.append(
                {
                    "table_key": table.table_key,
                    "label": table.label,
                    "row_count": table.row_count,
                    "data_version": table.data_version,
                    "is_main": table.is_main,
                    "public_visible": table.public_visible,
                    "member_visible": table.member_visible,
                    "row_scope": table.row_scope,
                    "schema_version": schema_version,
                    "columns": columns,
                }
            )
        data: dict[str, Any] = {
            "app_id": row.app_id,
            "name": row.name,
            "description": row.description,
            "agent_id": row.agent_id,
            "owner_user_id": row.owner_user_id,
            "permission": decision.role,
            "capabilities": service.capability_list(row),
            "has_html": await service.has_html(row),
            "tables": tables,
        }
        url = self._app_url(row.app_id)
        if url:
            data["url"] = url
        return data, False

    async def _get_html(self, user: Any, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        app_id = str(arguments.get("app_id") or "").strip()
        try:
            service, (row, _decision) = self._authorized_row(user, app_id, Action.VIEW_APP)
        except _ToolFailure as exc:
            return {"error": str(exc)}, True
        try:
            html = await service.read_html(row, validate=True) or ""
        except Exception:
            logger.exception(
                "miniapp_get_html read failed app=%s user=%s",
                app_id,
                getattr(user, "id", None),
            )
            return (
                {"error": "failed to read MiniApp HTML", "code": "MINIAPP_HTML_READ_FAILED"},
                True,
            )
        try:
            max_bytes = int(arguments.get("max_bytes") or 120000)
        except (TypeError, ValueError):
            max_bytes = 120000
        max_bytes = max(1000, min(1_000_000, max_bytes))
        raw = html.encode("utf-8")
        truncated = len(raw) > max_bytes
        text = raw[:max_bytes].decode("utf-8", errors="ignore") if truncated else html
        return (
            {
                "app_id": row.app_id,
                "html": text,
                "bytes": len(raw),
                "total_bytes": len(raw),
                "truncated": truncated,
                "has_html": bool(html),
            },
            False,
        )


class _ToolFailure(ValueError):
    """A user-facing tool failure returned as an MCP error result."""


def _public_tool_error(data: dict[str, Any]) -> dict[str, Any]:
    """Strip internal permission-card details from an app tool error."""
    message = data.get("error")
    if not isinstance(message, str) or not message:
        message = "tool execution failed"
    code: str | None = None
    details = data.get("data")
    if isinstance(details, dict):
        raw_code = details.get("code")
        if isinstance(raw_code, str) and raw_code:
            code = raw_code
    if code is None:
        raw_code = data.get("code")
        if isinstance(raw_code, str) and raw_code:
            code = raw_code
    result: dict[str, Any] = {"error": message}
    if code is not None:
        result["code"] = code
    return result
