"""Process-local rate limits for OAuth public endpoints.

Limits are keyed by endpoint and client address, matching the public-link
limiter in ``octop.infra.apps.limits``: they protect a single process and are
not shared across workers.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field

REGISTER_LIMIT_PER_HOUR = 20
REGISTER_WINDOW_SECONDS = 3600
TOKEN_LIMIT_PER_MINUTE = 120
TOKEN_WINDOW_SECONDS = 60
REVOKE_LIMIT_PER_MINUTE = 60
REVOKE_WINDOW_SECONDS = 60


class OAuthRateLimited(Exception):
    """Raised when an OAuth endpoint caller exceeds its quota."""

    def __init__(self, retry_after: int) -> None:
        super().__init__("too many requests")
        self.retry_after = max(1, int(retry_after))


@dataclass
class _Window:
    calls: deque[float] = field(default_factory=deque)


_WINDOWS: dict[tuple[str, str], _Window] = {}


def _budget(kind: str) -> tuple[int, int]:
    if kind == "register":
        return REGISTER_LIMIT_PER_HOUR, REGISTER_WINDOW_SECONDS
    if kind == "token":
        return TOKEN_LIMIT_PER_MINUTE, TOKEN_WINDOW_SECONDS
    if kind == "revoke":
        return REVOKE_LIMIT_PER_MINUTE, REVOKE_WINDOW_SECONDS
    raise ValueError(f"unknown OAuth rate limit kind: {kind}")


def check_oauth_rate_limit(kind: str, key: str, *, now: float | None = None) -> None:
    """Consume one quota unit for ``(kind, key)`` or raise ``OAuthRateLimited``."""
    limit, window_seconds = _budget(kind)
    current = time.monotonic() if now is None else now
    window = _WINDOWS.setdefault((kind, key or "unknown"), _Window())
    cutoff = current - window_seconds
    while window.calls and window.calls[0] <= cutoff:
        window.calls.popleft()
    if len(window.calls) >= limit:
        oldest = window.calls[0] if window.calls else current
        raise OAuthRateLimited(int(window_seconds - (current - oldest)) + 1)
    window.calls.append(current)


def reset_for_tests() -> None:
    _WINDOWS.clear()


__all__ = [
    "OAuthRateLimited",
    "REGISTER_LIMIT_PER_HOUR",
    "REGISTER_WINDOW_SECONDS",
    "REVOKE_LIMIT_PER_MINUTE",
    "REVOKE_WINDOW_SECONDS",
    "TOKEN_LIMIT_PER_MINUTE",
    "TOKEN_WINDOW_SECONDS",
    "check_oauth_rate_limit",
    "reset_for_tests",
]
