"""Structured logging context and secret redaction helpers.

Context variables propagate through asyncio tasks and ``asyncio.to_thread`` so
request traces, replica identity, and turn identifiers can be attached to log
lines without passing them through every call signature.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Any

TRACE_ID_HEADER = "X-Octop-Trace-Id"

_TRACE_ID: ContextVar[str] = ContextVar("octop_log_trace_id", default="")
_INSTANCE_ID: ContextVar[str] = ContextVar("octop_log_instance_id", default="")
_AGENT_ID: ContextVar[str] = ContextVar("octop_log_agent_id", default="")
_THREAD_ID: ContextVar[str] = ContextVar("octop_log_thread_id", default="")

_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_QUERY_SECRET_RE = re.compile(
    r"(?i)\b(access_token|refresh_token|token|api[_-]?key|secret|password|passwd)"
    r"=([^&\s\"']+)"
)
_HEADER_SECRET_RE = re.compile(
    r"(?i)\b(authorization|api[_-]?key|password|passwd|secret)\s*([:=])\s*([^\s,;]+)"
)
_PREFIXED_KEY_RE = re.compile(r"\b(?:sk|pk|ghp|gho|xox[baprs])[-_][A-Za-z0-9_-]{8,}\b")


def new_trace_id() -> str:
    return f"tr_{uuid.uuid4().hex[:16]}"


def set_log_instance_id(instance_id: str) -> None:
    _INSTANCE_ID.set(str(instance_id or ""))


def current_trace_id() -> str:
    return _TRACE_ID.get()


def current_log_context() -> dict[str, str]:
    return {
        key: value
        for key, value in (
            ("trace_id", _TRACE_ID.get()),
            ("instance_id", _INSTANCE_ID.get()),
            ("agent_id", _AGENT_ID.get()),
            ("thread_id", _THREAD_ID.get()),
        )
        if value
    }


def push_log_context(
    *,
    trace_id: str | None = None,
    agent_id: str | None = None,
    thread_id: str | None = None,
    instance_id: str | None = None,
) -> list[tuple[ContextVar[str], Token[str]]]:
    tokens: list[tuple[ContextVar[str], Token[str]]] = []
    for var, value in (
        (_TRACE_ID, trace_id),
        (_INSTANCE_ID, instance_id),
        (_AGENT_ID, agent_id),
        (_THREAD_ID, thread_id),
    ):
        if value is not None:
            tokens.append((var, var.set(str(value))))
    return tokens


def reset_log_context(tokens: list[tuple[ContextVar[str], Token[str]]]) -> None:
    for var, token in reversed(tokens):
        var.reset(token)


@contextmanager
def log_context(
    *,
    trace_id: str | None = None,
    agent_id: str | None = None,
    thread_id: str | None = None,
    instance_id: str | None = None,
) -> Iterator[None]:
    tokens = push_log_context(
        trace_id=trace_id,
        agent_id=agent_id,
        thread_id=thread_id,
        instance_id=instance_id,
    )
    try:
        yield
    finally:
        reset_log_context(tokens)


@contextmanager
def trace_scope(trace_id: str | None = None) -> Iterator[str]:
    value = (trace_id or "").strip() or new_trace_id()
    tokens = push_log_context(trace_id=value)
    try:
        yield value
    finally:
        reset_log_context(tokens)


def redact_log_text(text: str) -> str:
    """Mask credentials and bearer tokens that could reach server logs."""
    if not text:
        return text
    value = _BEARER_RE.sub("Bearer [REDACTED]", text)
    value = _QUERY_SECRET_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", value)
    value = _HEADER_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)} [REDACTED]", value)
    value = _PREFIXED_KEY_RE.sub("[REDACTED]", value)
    return value


def format_log_context_suffix(record: Any) -> str:
    """Return `` [trace=... instance=... agent=... thread=...]`` for a log record."""
    parts: list[str] = []
    context = current_log_context()
    values = {
        "trace": getattr(record, "trace_id", None) or context.get("trace_id", ""),
        "instance": getattr(record, "instance_id", None) or context.get("instance_id", ""),
        "agent": getattr(record, "agent", None) or context.get("agent_id", ""),
        "thread": getattr(record, "thread_id", None) or context.get("thread_id", ""),
    }
    if not values["agent"]:
        try:
            from octop_harness.observability.logging import current_log_agent_id

            values["agent"] = current_log_agent_id() or ""
        except Exception:  # noqa: BLE001
            values["agent"] = ""
    for key, value in values.items():
        text = str(value or "").strip()
        if text:
            parts.append(f"{key}={text}")
    if not parts:
        return ""
    return " [" + " ".join(parts) + "]"


__all__ = [
    "TRACE_ID_HEADER",
    "current_log_context",
    "current_trace_id",
    "format_log_context_suffix",
    "log_context",
    "new_trace_id",
    "push_log_context",
    "redact_log_text",
    "reset_log_context",
    "set_log_instance_id",
    "trace_scope",
]
