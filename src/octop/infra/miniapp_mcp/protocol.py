"""MCP JSON-RPC protocol for the external OctopOS MiniApp gateway."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS

if TYPE_CHECKING:
    from octop.infra.users.identity import User

    from .service import MiniappMcpService

logger = logging.getLogger(__name__)

SCOPE_READ = "miniapp.read"
SCOPE_WRITE = "miniapp.write"

INSTRUCTIONS = (
    "OctopOS MiniApp tools. Typical flow: miniapp_create (define columns) -> "
    "miniapp_write_html (self-contained single-file HTML using the window.octopApp "
    "SDK) -> miniapp_append_row (seed data) -> miniapp_share_link or return the app URL. "
    "Use miniapp_get / miniapp_get_html before editing an existing app."
)


class InsufficientScopeError(Exception):
    """The caller's OAuth token lacks the scope a tool requires."""

    def __init__(self, scope: str) -> None:
        super().__init__(f"insufficient_scope: {scope}")
        self.scope = scope


def _annotations(
    title: str,
    *,
    read_only: bool = False,
    destructive: bool = False,
    idempotent: bool = False,
) -> dict[str, Any]:
    return {
        "title": title,
        "readOnlyHint": read_only,
        "destructiveHint": destructive,
        "idempotentHint": idempotent,
        "openWorldHint": False,
    }


# ``internal`` names the reused ``app_*`` StructuredTool; its JSON Schema is
# taken from the tool's args model at runtime. Custom tools carry inputSchema.
TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "miniapp_list",
        "description": (
            "List MiniApps the signed-in OctopOS user can access (owned or shared). "
            "Returns app_id, name, permission, row counts, tables count and links."
        ),
        "scope": SCOPE_READ,
        "annotations": _annotations("List MiniApps", read_only=True, idempotent=True),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "miniapp_list_agents",
        "description": (
            "List OctopOS agents the user may use as the workspace owner of a new "
            "MiniApp. Pass the chosen agent_id to miniapp_create; when omitted, "
            "miniapp_create picks the first owned (or shared) agent."
        ),
        "scope": SCOPE_READ,
        "annotations": _annotations("List OctopOS agents", read_only=True, idempotent=True),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "miniapp_get",
        "description": (
            "Get one MiniApp's metadata, tables and column schemas. Call this before "
            "changing an existing MiniApp."
        ),
        "scope": SCOPE_READ,
        "annotations": _annotations("Get MiniApp details", read_only=True, idempotent=True),
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_id": {"type": "string", "description": "App id from miniapp_list."}
            },
            "required": ["app_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "miniapp_get_html",
        "description": (
            "Read the MiniApp's current single-file HTML so it can be edited. Large "
            "pages are truncated; check truncated and total_bytes."
        ),
        "scope": SCOPE_READ,
        "annotations": _annotations("Read MiniApp HTML", read_only=True, idempotent=True),
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_id": {"type": "string", "description": "App id from miniapp_list."},
                "max_bytes": {
                    "type": "integer",
                    "minimum": 1000,
                    "maximum": 1000000,
                    "default": 120000,
                    "description": "Maximum HTML bytes to return (default 120000).",
                },
            },
            "required": ["app_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "miniapp_create",
        "description": (
            "Create an OctopOS MiniApp: a single-file HTML interface backed by a "
            "structured table. Define 1-50 columns up front (name snake_case, label, "
            "type string|text|integer|number|boolean|date|datetime|enum|reference, "
            "required, values for enum, pii for sensitive columns), then call "
            "miniapp_write_html to build the page and miniapp_append_row to add data. "
            "Returns app_id and a dashboard URL."
        ),
        "internal": "app_create",
        "scope": SCOPE_WRITE,
        "annotations": _annotations("Create MiniApp"),
        "extra_properties": {
            "agent_id": {
                "type": "string",
                "description": (
                    "Optional OctopOS agent that hosts the app workspace. Omit to use "
                    "the first accessible agent (see miniapp_list_agents)."
                ),
            }
        },
    },
    {
        "name": "miniapp_add_table",
        "description": (
            "Add another table (its own columns and rows) to an existing MiniApp. "
            "An app can have at most 12 tables."
        ),
        "internal": "app_add_table",
        "scope": SCOPE_WRITE,
        "annotations": _annotations("Add table"),
    },
    {
        "name": "miniapp_add_columns",
        "description": (
            "Append columns to an existing MiniApp table. Existing columns cannot be "
            "renamed or removed; existing rows get empty cells."
        ),
        "internal": "app_update_schema",
        "scope": SCOPE_WRITE,
        "annotations": _annotations("Add columns"),
    },
    {
        "name": "miniapp_alter_schema",
        "description": (
            "Rename, drop or retype columns of a MiniApp table. Every existing row "
            "is migrated; the change is rejected when a row does not fit the new schema."
        ),
        "internal": "app_alter_schema",
        "scope": SCOPE_WRITE,
        "annotations": _annotations("Alter schema", destructive=True),
    },
    {
        "name": "miniapp_write_html",
        "description": (
            "Write the complete single-file HTML interface of a MiniApp (overwrites the "
            "previous page, max 512 KB). Keep CSS and JS inline; remote scripts/styles/"
            "images/fonts and fetch() are blocked. Use the injected window.octopApp SDK "
            "(schema, listRows, tables, appendRow, updateRow, updateRows, deleteRow, "
            "aggregate) and call listRows() on load to render current data."
        ),
        "internal": "app_write_html",
        "scope": SCOPE_WRITE,
        "annotations": _annotations("Write MiniApp HTML", idempotent=True),
    },
    {
        "name": "miniapp_read_rows",
        "description": (
            "Read one page of rows from a MiniApp table (limit 1-500, offset). Each "
            "row includes row_id and version for later updates or deletes."
        ),
        "internal": "app_read_data",
        "scope": SCOPE_READ,
        "annotations": _annotations("Read rows", read_only=True, idempotent=True),
    },
    {
        "name": "miniapp_append_row",
        "description": (
            "Append one row to a MiniApp table. Unknown columns or type mismatches are "
            "rejected. Pass client_request_id for idempotent retries."
        ),
        "internal": "app_append_row",
        "scope": SCOPE_WRITE,
        "annotations": _annotations("Append row", idempotent=True),
    },
    {
        "name": "miniapp_update_row",
        "description": (
            "Update one row by row_id (from miniapp_read_rows). Pass expected_version "
            "to avoid overwriting concurrent changes."
        ),
        "internal": "app_update_row",
        "scope": SCOPE_WRITE,
        "annotations": _annotations("Update row", idempotent=True),
    },
    {
        "name": "miniapp_delete_row",
        "description": (
            "Delete one row by row_id (destructive). Pass expected_version; confirm "
            "with the user before deleting."
        ),
        "internal": "app_delete_row",
        "scope": SCOPE_WRITE,
        "annotations": _annotations("Delete row", destructive=True, idempotent=True),
    },
    {
        "name": "miniapp_set_capabilities",
        "description": (
            "Replace a MiniApp's page capability list (owner/admin only). Only low-risk "
            "capabilities can be set here; high-risk ones (ai.generate, external.fetch, "
            "external.write, events.emit, game.launch, schedules.manage) must be enabled "
            "by the owner in the OctopOS app detail page."
        ),
        "internal": "app_set_capabilities",
        "scope": SCOPE_WRITE,
        "annotations": _annotations("Set page capabilities", idempotent=True),
    },
    {
        "name": "miniapp_share_link",
        "description": (
            "Get or rotate a MiniApp's read-only public link (owner/admin only). "
            "Returns content blocks with the anonymous public link; rotating "
            "invalidates previously shared links. Ask before rotating."
        ),
        "internal": "app_share_link",
        "scope": SCOPE_WRITE,
        "annotations": _annotations("Get or rotate share link"),
    },
    {
        "name": "miniapp_access_link",
        "description": (
            "Create a one-time personal passwordless link that signs the current "
            "OctopOS user in and opens this MiniApp directly (no password prompt). "
            "Use this when the user wants to open the app themselves in a browser. "
            "The link is single-use and short-lived (default 600s, max 3600s); never "
            "share it with other people."
        ),
        "scope": SCOPE_WRITE,
        "annotations": _annotations("Create passwordless access link"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_id": {"type": "string", "description": "App id from miniapp_list."},
                "ttl_seconds": {
                    "type": "integer",
                    "minimum": 60,
                    "maximum": 3600,
                    "default": 600,
                    "description": "Link lifetime in seconds (default 600 = 10 minutes).",
                },
            },
            "required": ["app_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "miniapp_apps_link",
        "description": (
            "Create a one-time passwordless login link that signs the current "
            "OctopOS user in and opens the MiniApp list page (/apps/all). Use this "
            "when the user wants to browse all their MiniApps in the dashboard. The "
            "link is single-use and short-lived (default 600s, max 3600s); it grants "
            "a full OctopOS session for that user — never share it."
        ),
        "scope": SCOPE_WRITE,
        "annotations": _annotations("Create passwordless apps-list link"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ttl_seconds": {
                    "type": "integer",
                    "minimum": 60,
                    "maximum": 3600,
                    "default": 600,
                    "description": "Link lifetime in seconds (default 600 = 10 minutes).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "miniapp_delete",
        "description": (
            "Permanently delete a MiniApp and all of its data (destructive; owner/admin "
            "only). Always confirm with the user before calling."
        ),
        "internal": "app_delete",
        "scope": SCOPE_WRITE,
        "annotations": _annotations("Delete MiniApp", destructive=True),
    },
]

TOOL_SCOPES: dict[str, str] = {spec["name"]: spec["scope"] for spec in TOOL_SPECS}


def _ok(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    if request_id is None:
        return {}
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _tool_result(request_id: Any, result: dict[str, Any], *, is_error: bool) -> dict[str, Any]:
    return _ok(
        request_id,
        {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                }
            ],
            "structuredContent": result,
            "isError": is_error,
        },
    )


async def handle_miniapp_mcp_request(
    *,
    service: MiniappMcpService,
    user: User,
    scopes: set[str] | None,
    body: dict[str, Any],
) -> dict[str, Any]:
    method = body.get("method")
    request_id = body.get("id")
    params = body.get("params") or {}

    if method == "initialize":
        requested = str(params.get("protocolVersion") or "") if isinstance(params, dict) else ""
        protocol = (
            requested
            if requested in SUPPORTED_PROTOCOL_VERSIONS
            else SUPPORTED_PROTOCOL_VERSIONS[-1]
        )
        return _ok(
            request_id,
            {
                "protocolVersion": protocol,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {
                    "name": "octopos-miniapps",
                    "version": _server_version(),
                },
                "instructions": INSTRUCTIONS,
            },
        )

    if method == "notifications/initialized":
        return {}
    if method == "ping":
        return _ok(request_id, {})
    if method == "tools/list":
        return _ok(request_id, {"tools": service.tool_definitions()})
    if method != "tools/call":
        return _error(request_id, -32601, f"Method not found: {method}")

    if not isinstance(params, dict):
        return _error(request_id, -32602, "tools/call params must be an object")
    name = str(params.get("name") or "")
    arguments = params.get("arguments") or {}
    if not isinstance(arguments, dict):
        return _tool_result(request_id, {"error": "arguments must be an object"}, is_error=True)
    nested = arguments.get("kwargs")
    if set(arguments) == {"kwargs"} and isinstance(nested, dict):
        arguments = nested

    required_scope = TOOL_SCOPES.get(name)
    if required_scope is None:
        return _tool_result(request_id, {"error": f"unknown tool: {name}"}, is_error=True)
    if scopes is not None and required_scope not in scopes:
        raise InsufficientScopeError(required_scope)

    try:
        result, is_error = await service.call_tool(name, arguments, user=user)
    except Exception:
        logger.exception("miniapp MCP tool %s failed", name)
        return _tool_result(request_id, {"error": "internal error"}, is_error=True)
    return _tool_result(request_id, result, is_error=is_error)


def _server_version() -> str:
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as _pkg_version

    try:
        return _pkg_version("octop")
    except PackageNotFoundError:
        return "0.0.0"
