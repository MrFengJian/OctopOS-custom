"""Bind a per-request trace id to the structured logging context."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from octop.infra.log_context import TRACE_ID_HEADER, trace_scope

_INSTALL_ATTR = "_octop_log_context_installed"


def install(app: Any) -> None:
    if getattr(app, _INSTALL_ATTR, False):
        return
    setattr(app, _INSTALL_ATTR, True)

    @app.middleware("http")  # type: ignore[untyped-decorator]
    async def _trace_context(
        request: Any,
        call_next: Callable[[Any], Awaitable[Any]],
    ) -> Any:
        headers = getattr(request, "headers", None)
        incoming = ""
        if headers is not None:
            incoming = str(headers.get(TRACE_ID_HEADER) or headers.get("x-request-id") or "")
        with trace_scope(incoming) as trace_id:
            response = await call_next(request)
        response.headers.setdefault(TRACE_ID_HEADER, trace_id)
        return response


__all__ = ["install"]
