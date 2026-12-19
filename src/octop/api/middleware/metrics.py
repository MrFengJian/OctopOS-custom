"""HTTP request metrics middleware for Prometheus exposition."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any

from octop.infra.metrics_prometheus import record_http_request

_INSTALL_ATTR = "_octop_http_metrics_installed"


def _route_template(scope: Any) -> str:
    raw_path = str(scope.get("path") or "")
    if not raw_path:
        return "unmatched"
    params = scope.get("path_params")
    if isinstance(params, dict) and params:
        replacements = {
            str(value): f"{{{key}}}"
            for key, value in params.items()
            if value is not None and str(value) != ""
        }
        if replacements:
            segments = raw_path.split("/")
            for index, segment in enumerate(segments):
                replacement = replacements.get(segment)
                if replacement is not None:
                    segments[index] = replacement
            return "/".join(segments)
    if scope.get("route") is None:
        return "unmatched"
    return raw_path


def install(app: Any) -> None:
    if getattr(app, _INSTALL_ATTR, False):
        return
    setattr(app, _INSTALL_ATTR, True)

    @app.middleware("http")  # type: ignore[untyped-decorator]
    async def _http_metrics(
        request: Any,
        call_next: Callable[[Any], Awaitable[Any]],
    ) -> Any:
        path = str(getattr(request.url, "path", "") or "")
        if not path.startswith("/api/"):
            return await call_next(request)
        started = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = int(getattr(response, "status_code", 500))
            return response
        finally:
            record_http_request(
                method=str(getattr(request, "method", "") or ""),
                route=_route_template(request.scope),
                status=status,
                duration_seconds=time.perf_counter() - started,
            )


__all__ = ["install"]
