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
from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS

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
from octop.infra.oauth.service import MCP_RESOURCE_PATH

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


def _challenge(
    request: Request,
    server: Any,
    *,
    error: str | None = None,
    scope: str | None = None,
) -> str:
    parts = [f'resource_metadata="{_issuer(request, server)}{RESOURCE_METADATA_PATH}"']
    if error:
        parts.insert(0, f'error="{error}"')
    if scope:
        parts.append(f'scope="{scope}"')
    return "Bearer " + ", ".join(parts)


def _unauthorized(request: Request, server: Any, *, error: str | None = None) -> JSONResponse:
    body: dict[str, Any] = {"error": error or "invalid_token"}
    return JSONResponse(
        status_code=401,
        content=body,
        headers={
            "WWW-Authenticate": _challenge(request, server, error=error),
            "Cache-Control": "no-store",
        },
    )


def _tool_error_response(
    request: Request, server: Any, body: dict[str, Any], message: str
) -> JSONResponse:
    del request, server
    request_id = body.get("id")
    payload: dict[str, Any] = {"error": message}
    content: dict[str, Any] = {
        "content": [{"type": "text", "text": json.dumps(payload)}],
        "structuredContent": payload,
        "isError": True,
    }
    return JSONResponse(
        content={"jsonrpc": "2.0", "id": request_id, "result": content},
        headers={"Cache-Control": "no-store"},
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
    if purpose == PURPOSE_OAUTH:
        # An OAuth token only works for the MCP resource it was issued for, and
        # only while its grant family and client are still alive.
        expected_resource = f"{_issuer(request, server)}{MCP_RESOURCE_PATH}"
        if str(payload.get("resource") or "") != expected_resource:
            return _unauthorized(request, server, error="invalid_token")
        family_id = str(payload.get("family_id") or "")
        if not family_id or not server.services.oauth_repo.family_is_active(family_id):
            return _unauthorized(request, server, error="invalid_token")
        client_id = str(payload.get("client_id") or "")
        client = server.services.oauth_repo.get_client(client_id) if client_id else None
        if client is None or client.disabled_at is not None:
            return _unauthorized(request, server, error="invalid_token")
    try:
        user = resolve_user_from_token(server, raw, method=request.method, path=request.url.path)
    except OctopError:
        return _unauthorized(request, server, error="invalid_token")
    scopes: set[str] | None = None
    if purpose == PURPOSE_OAUTH:
        scopes = {item for item in str(payload.get("oauth_scope") or "").split() if item}
    return user, scopes


def _mcp_headers(
    request: Request, body: dict[str, Any], response: dict[str, Any] | None = None
) -> dict[str, str]:
    headers = {"content-type": "application/json"}
    session_id = request.headers.get(MCP_SESSION_HEADER)
    if str(body.get("method") or "") == "initialize":
        session_id = secrets.token_urlsafe(16)
    if session_id:
        headers[MCP_SESSION_HEADER] = session_id
    protocol: str | None = None
    result = response.get("result") if isinstance(response, dict) else None
    if isinstance(result, dict):
        negotiated = result.get("protocolVersion")
        if isinstance(negotiated, str) and negotiated in SUPPORTED_PROTOCOL_VERSIONS:
            protocol = negotiated
    if protocol is None:
        requested = request.headers.get(MCP_PROTOCOL_HEADER)
        if requested in SUPPORTED_PROTOCOL_VERSIONS:
            protocol = requested
    if protocol is None:
        protocol = SUPPORTED_PROTOCOL_VERSIONS[-1]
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
        return JSONResponse(
            status_code=400,
            content={"error": "invalid JSON body"},
            headers={"Cache-Control": "no-store"},
        )
    if not isinstance(body, dict):
        return JSONResponse(
            status_code=400,
            content={"error": "expected JSON object"},
            headers={"Cache-Control": "no-store"},
        )
    if str(body.get("method") or "").startswith("notifications/"):
        return Response(status_code=202, headers={"Cache-Control": "no-store"})

    service = MiniappMcpService(server=server, origin=str(request.base_url).rstrip("/"))
    try:
        response = await handle_miniapp_mcp_request(
            service=service, user=user, scopes=scopes, body=body
        )
    except InsufficientScopeError as exc:
        return JSONResponse(
            status_code=403,
            content={"error": "insufficient_scope", "scope": exc.scope},
            headers={
                "WWW-Authenticate": _challenge(
                    request, server, error="insufficient_scope", scope=exc.scope
                ),
                "Cache-Control": "no-store",
            },
        )
    except Exception:
        logger.exception("miniapp MCP request failed")
        return _tool_error_response(request, server, body, "internal error")
    return JSONResponse(content=response or {}, headers=_mcp_headers(request, body, response))


@router.get("/mcp/miniapps", summary="Open the OctopOS MiniApp MCP event stream")
async def miniapp_mcp_get(request: Request, server: Any = Depends(get_server)) -> Response:
    identity = _resolve_identity(request, server)
    if isinstance(identity, JSONResponse):
        return identity
    if not request.headers.get(MCP_SESSION_HEADER):
        return JSONResponse(status_code=405, content={"error": "missing mcp-session-id"})

    async def _keepalive() -> Any:
        yield ": keepalive\n\n"
        while not await request.is_disconnected():
            await asyncio.sleep(25)
            yield ": keepalive\n\n"

    return StreamingResponse(
        _keepalive(),
        media_type="text/event-stream",
        headers={
            "cache-control": "no-cache",
            "connection": "keep-alive",
            "x-accel-buffering": "no",
        },
    )


@router.delete("/mcp/miniapps", status_code=204, summary="Close a MiniApp MCP session")
async def miniapp_mcp_delete(request: Request, server: Any = Depends(get_server)) -> Response:
    identity = _resolve_identity(request, server)
    if isinstance(identity, JSONResponse):
        return identity
    return Response(status_code=204)
