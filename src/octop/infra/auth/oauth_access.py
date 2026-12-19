"""Where an OAuth 2.1 access token may be used as a bearer credential.

OAuth tokens are issued by the built-in authorization server for external MCP
clients (WorkBuddy connectors). They must never act as dashboard access tokens:
the API only accepts them on the MCP resource paths listed here (mirrors the
``agent`` token boundary in :mod:`octop.infra.auth.agent_access`).
"""

from __future__ import annotations

from urllib.parse import unquote

# MCP servers hosted by OctopOS. Keep the trailing slash: a sibling path that
# merely starts with the same characters is not covered.
OAUTH_RESOURCE_PREFIXES = ("/api/mcp/",)


def oauth_request_allowed(path: str | None) -> bool:
    """Return whether an ``oauth`` token may call ``path``."""
    if not path:
        return False
    decoded = unquote(path.split("?", 1)[0].split("#", 1)[0])
    if "\\" in decoded or "//" in decoded:
        return False
    if any(seg in (".", "..") for seg in decoded.split("/")):
        return False
    return any(decoded == p.rstrip("/") or decoded.startswith(p) for p in OAUTH_RESOURCE_PREFIXES)
