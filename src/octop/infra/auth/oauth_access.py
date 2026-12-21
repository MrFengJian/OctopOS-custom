"""Where an OAuth 2.1 access token may be used as a bearer credential.

OAuth tokens are issued by the built-in authorization server for external MCP
clients (WorkBuddy connectors). They must never act as dashboard access tokens:
the API only accepts them on the MCP resource paths listed here (mirrors the
``agent`` token boundary in :mod:`octop.infra.auth.agent_access`).
"""

from __future__ import annotations

from urllib.parse import unquote

# Exact MCP resource paths hosted by OctopOS. Do not widen this to a prefix:
# sibling MCP endpoints (for example ``/api/mcp/agents``) have their own auth
# model and must not accept a MiniApp OAuth token.
OAUTH_RESOURCE_PATHS = ("/api/mcp/miniapps",)


def normalize_request_path(path: str | None) -> str | None:
    """Return a path safe for allowlist checks, or ``None`` for traversal tricks."""
    if not path:
        return None
    decoded = unquote(path.split("?", 1)[0].split("#", 1)[0])
    if "\\" in decoded or "//" in decoded:
        return None
    if any(seg in (".", "..") for seg in decoded.split("/")):
        return None
    return decoded


def oauth_request_allowed(path: str | None) -> bool:
    """Return whether an ``oauth`` token may call ``path``."""
    decoded = normalize_request_path(path)
    if decoded is None:
        return False
    return any(decoded == p or decoded == f"{p}/" for p in OAUTH_RESOURCE_PATHS)
