"""Read-only bearer token for Prometheus metrics scraping."""

from __future__ import annotations

import hmac
import os
from typing import Any

METRICS_TOKEN_ENV = "OCTOP_METRICS_TOKEN"
METRICS_PROMETHEUS_PATH = "/api/admin/metrics/prometheus"


def configured_metrics_token() -> str:
    return os.environ.get(METRICS_TOKEN_ENV, "").strip()


def metrics_token_matches(raw: str | None) -> bool:
    expected = configured_metrics_token()
    if not expected or not raw:
        return False
    return hmac.compare_digest(raw, expected)


def is_metrics_token_request(request: Any) -> bool:
    """True for ``GET /api/admin/metrics/prometheus`` with the configured token."""
    if str(getattr(request, "method", "")).upper() != "GET":
        return False
    url = getattr(request, "url", None)
    if str(getattr(url, "path", "") or "") != METRICS_PROMETHEUS_PATH:
        return False
    headers = getattr(request, "headers", None)
    authorization = str(headers.get("authorization") or "") if headers is not None else ""
    if not authorization.lower().startswith("bearer "):
        return False
    return metrics_token_matches(authorization[7:].strip())


__all__ = [
    "METRICS_PROMETHEUS_PATH",
    "METRICS_TOKEN_ENV",
    "configured_metrics_token",
    "is_metrics_token_request",
    "metrics_token_matches",
]
