"""Authenticated Streamable HTTP MCP endpoint for external MiniApp clients.

This is the OAuth 2.1 resource server side of ``/api/mcp/miniapps``: missing
credentials return ``401`` with ``WWW-Authenticate: Bearer resource_metadata=…``
so WorkBuddy connectors can discover the authorization server, and a token
without the required ``miniapp.read`` / ``miniapp.write`` scope gets ``403
insufficient_scope``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from octop.api.deps import extract_raw_token, get_server, resolve_user_from_token
from octop.infra.auth.tokens import (
    PURPOSE_AGENT,
    PURPOSE_OAUTH,
    InvalidToken,
    decode_token,
    token_purpose,
)
from octop.infra.errors import OctopError
from octop.infra.miniapp_mcp.protocol import (
    InsufficientScopeError,
    handle_miniapp_mcp_request,
)
from octop.infra.miniapp_mcp.service import MiniappMcpService

logger = logging.getLogger(__name__)

router = APIRouter()

MCP_SESSION_HEADER = "mcp-session-id"
MCP_PROTOCOL_HEADER = "mcp-protocol-version"
RESOURCE_METADATA_PATH = "/.well-known/oauth-protected-resource"


def _issuer(request: Request, server: Any) -> str:
    base = ""
    if server.services is not None:
        base = str(getattr(server.services.config, "public_base_url", "") or "").strip()
    if base:
        return base.rstrip("/")
    return str(request.base_url).rstrip("/")


def _challenge(request: Request, server: Any, *, error: str | None = None) -> str:
    parts = [f'resource_metadata="{_issuer(request, server)}{RESOURCE_METADATA_PATH}"']
    if error:
        parts.insert(0, f'error="{error}"')
    return "Bearer " + ", ".join(parts)


def _unauthorized(request: Request, server: Any, *, error: str | None = None) -> JSONResponse:
    body: dict[str, Any] = {"error": error or "invalid_token"}
    return JSONResponse(
        status_code=401,
        content=body,
        headers={"WWW-Authenticate": _challenge(request, server, error=error)},
    )


def _tool_error_response(
    request: Request, server: Any, body: dict[str, Any], message: str
) -> JSONResponse:
    request_id = body.get("id")
    payload: dict[str, Any] = {"error": message}
    content: dict[str, Any] = {
        "content": [{"type": "text", "text": json.dumps(payload)}],
        "structuredContent": payload,
        "isError": True,
    }
    return JSONResponse(
        content={"jsonrpc": "2.0", "id": request_id, "result": content},
    )


def _resolve_identity(request: Request, server: Any) -> tuple[Any, set[str] | None] | JSONResponse:
    """Return ``(user, scopes)`` or a ready-made 401/403 response."""
    raw = extract_raw_token(
        authorization=request.headers.get("authorization"),
        access_token=request.query_params.get("access_token"),
    )
    if not raw:
        return _unauthorized(request, server)
    if server.services is None:
        return _unauthorized(request, server, error="invalid_token")
    secret = server.services.secret_repo.get("jwt")
    if secret is None:
        return _unauthorized(request, server, error="invalid_token")
    try:
        payload = decode_token(secret, raw)
        purpose = token_purpose(payload)
    except (InvalidToken, ValueError):
        return _unauthorized(request, server, error="invalid_token")
    if purpose == PURPOSE_AGENT:
        return _unauthorized(request, server, error="invalid_token")
    try:
        user = resolve_user_from_token(server, raw, method=request.method, path=request.url.path)
    except OctopError:
        return _unauthorized(request, server, error="invalid_token")
    scopes: set[str] | None = None
    if purpose == PURPOSE_OAUTH:
        scopes = {item for item in str(payload.get("oauth_scope") or "").split() if item}
    return user, scopes


def _mcp_headers(request: Request, body: dict[str, Any]) -> dict[str, str]:
    headers = {"content-type": "application/json"}
    session_id = request.headers.get(MCP_SESSION_HEADER)
    if str(body.get("method") or "") == "initialize":
        session_id = secrets.token_urlsafe(16)
    if session_id:
        headers[MCP_SESSION_HEADER] = session_id
    protocol = request.headers.get(MCP_PROTOCOL_HEADER)
    if protocol:
        headers[MCP_PROTOCOL_HEADER] = protocol
    return headers


@router.post("/mcp/miniapps", summary="Call OctopOS MiniApp tools through MCP")
async def miniapp_mcp_post(request: Request, server: Any = Depends(get_server)) -> Response:
    identity = _resolve_identity(request, server)
    if isinstance(identity, JSONResponse):
        return identity
    user, scopes = identity
    try:
        body = await request.json()
    except (json.JSONDecodeError, ValueError):
        return JSONResponse(status_code=400, content={"error": "invalid JSON body"})
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"error": "expected JSON object"})
    if str(body.get("method") or "") == "notifications/initialized":
        return Response(status_code=202)

    service = MiniappMcpService(server=server, origin=str(request.base_url).rstrip("/"))
    try:
        response = await handle_miniapp_mcp_request(
            service=service, user=user, scopes=scopes, body=body
        )
    except InsufficientScopeError as exc:
        return JSONResponse(
            status_code=403,
            content={"error": "insufficient_scope", "scope": exc.scope},
            headers={"WWW-Authenticate": _challenge(request, server, error="insufficient_scope")},
        )
    except Exception:
        logger.exception("miniapp MCP request failed")
        return _tool_error_response(request, server, body, "internal error")
    return JSONResponse(content=response or {}, headers=_mcp_headers(request, body))


@router.get("/mcp/miniapps", summary="Open the OctopOS MiniApp MCP event stream")
async def miniapp_mcp_get(request: Request, server: Any = Depends(get_server)) -> Response:
    identity = _resolve_identity(request, server)
    if isinstance(identity, JSONResponse):
        return identity
    if not request.headers.get(MCP_SESSION_HEADER):
        return JSONResponse(status_code=405, content={"error": "missing mcp-session-id"})

    async def _keepalive() -> Any:
        yield "event: message\ndata: \n\n"
        while True:
            await asyncio.sleep(3600)

    return StreamingResponse(
        _keepalive(),
        media_type="text/event-stream",
        headers={"cache-control": "no-cache", "connection": "keep-alive"},
    )


@router.delete("/mcp/miniapps", status_code=204, summary="Close a MiniApp MCP session")
async def miniapp_mcp_delete(request: Request, server: Any = Depends(get_server)) -> Response:
    identity = _resolve_identity(request, server)
    if isinstance(identity, JSONResponse):
        return identity
    return Response(status_code=204)
