"""Resolve the client address for security-sensitive decisions.

``X-Forwarded-For`` is caller-supplied, so anything that throttles or rate-limits
on it can be reset by varying one header. The rules here keep that header usable
behind a reverse proxy while refusing to trust it from an arbitrary peer:

* The direct peer address is always trusted.
* ``X-Forwarded-For`` is honoured only when the peer is in the trusted proxy
  list (``OCTOP_TRUSTED_PROXIES``; default: loopback only — a proxy on this host
  or in the same pod).
* The chain is walked right-to-left, skipping trusted proxies, and the first
  untrusted address is returned: a trusted proxy appends what it observed, so
  values to its left may have been supplied by the client itself.
"""

from __future__ import annotations

import ipaddress
import os
from functools import lru_cache
from typing import Any

UNKNOWN_CLIENT = "unknown"
TRUSTED_PROXIES_ENV = "OCTOP_TRUSTED_PROXIES"
_DEFAULT_TRUSTED_PROXIES = "127.0.0.0/8,::1,::ffff:127.0.0.0/104"

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def _peer_address(request: Any) -> str:
    client = getattr(request, "client", None)
    host = getattr(client, "host", None) if client is not None else None
    if (
        (not isinstance(host, str) or not host.strip())
        and isinstance(client, (tuple, list))
        and client
    ):
        host = client[0]
    return host.strip() if isinstance(host, str) and host.strip() else ""


def _normalize_host(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    if text.startswith("["):
        end = text.find("]")
        if end != -1:
            return text[1:end]
    if text.count(":") == 1:
        host, _, port = text.partition(":")
        if port.isdigit():
            return host
    return text


@lru_cache(maxsize=8)
def _trusted_networks(raw: str) -> tuple[IPNetwork, ...]:
    text = raw.strip() or _DEFAULT_TRUSTED_PROXIES
    networks: list[IPNetwork] = []
    for item in text.split(","):
        value = _normalize_host(item)
        if not value:
            continue
        try:
            networks.append(ipaddress.ip_network(value, strict=False))
        except ValueError:
            continue
    return tuple(networks)


def _is_trusted(address: str) -> bool:
    host = _normalize_host(address)
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    raw = os.environ.get(TRUSTED_PROXIES_ENV, "")
    return any(ip in network for network in _trusted_networks(raw))


def _forwarded_hops(request: Any) -> list[str]:
    headers = getattr(request, "headers", None)
    raw = headers.get("x-forwarded-for") if headers is not None else None
    if not raw:
        return []
    return [part.strip() for part in str(raw).split(",") if part.strip()]


def resolve_client_ip(request: Any) -> str:
    """The address to key rate limits on.

    Falls back to :data:`UNKNOWN_CLIENT` when the ASGI scope carries no peer
    (e.g. an in-process test client), which collapses those callers into a single
    bucket rather than giving each request a fresh one.
    """
    peer = _peer_address(request)
    if not peer:
        return UNKNOWN_CLIENT
    if _is_trusted(peer):
        hops = _forwarded_hops(request)
        for raw in reversed(hops):
            host = _normalize_host(raw)
            if not host:
                continue
            if not _is_trusted(host):
                return host
        if hops:
            return _normalize_host(hops[0]) or peer
    return peer
