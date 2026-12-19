"""Audit sensitive tool calls with actor, risk and an argument fingerprint.

MiniApp tools keep their dedicated ``miniapp.agent_tool`` row (risk tier, app
id). Shell, file and platform-API tools get an ``agent.tool`` row so host
access is reviewable: tool name, argument keys, a SHA-256 over sanitized
arguments, and — for shell commands and file paths — a redacted, truncated
head that is enough to correlate without copying secrets into the log.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Protocol

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.config import get_config
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

from octop.infra.agents.tool_scope import current_tool_context, current_tool_scope
from octop.infra.apps.im_guard import im_tool_denial
from octop.infra.apps.tool_policy import (
    APP_HITL_TOOL_NAMES,
    APP_TOOL_CATEGORIES,
    APP_TOOL_RISKS,
)

logger = logging.getLogger(__name__)

_SENSITIVE_KEY_HINTS = (
    "secret",
    "password",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "credential",
)

# Host-access tools get a generic ``agent.tool`` audit row.
_GENERIC_AUDIT_TOOLS = frozenset(
    {
        "bash",
        "execute",
        "shell",
        "read_file",
        "write_file",
        "edit_file",
        "delete",
        "grep",
        "ls",
        "octop_api",
    }
)
_COMMAND_HEAD_CHARS = 120
_PATH_CHARS = 200
_SECRET_IN_COMMAND = re.compile(
    r"(?i)\b(token|password|passwd|secret|api[_-]?key|authorization)(\s*[=:]\s*)([^\s'\"]+)"
)


def _redact_command(text: str) -> str:
    """Whitespace-collapsed, secret-redacted command head for the audit row."""
    cleaned = _SECRET_IN_COMMAND.sub(lambda m: f"{m.group(1)}{m.group(2)}***", text)
    cleaned = " ".join(cleaned.split())
    return cleaned[:_COMMAND_HEAD_CHARS]


def _safe_path(text: str) -> str:
    """Drop query strings (they can carry tokens) and cap the length."""
    return text.split("?", 1)[0][:_PATH_CHARS]


class AuditWriter(Protocol):
    def write(
        self,
        *,
        actor: str | None,
        action: str,
        target: str | None = None,
        payload: str | None = None,
    ) -> None: ...


def _sanitize(value: object) -> object:
    if isinstance(value, Mapping):
        cleaned: dict[str, object] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            cleaned[str(key)] = (
                "<redacted>"
                if any(hint in lowered for hint in _SENSITIVE_KEY_HINTS)
                else _sanitize(item)
            )
        return cleaned
    if isinstance(value, (list, tuple, set)):
        return [_sanitize(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return f"<{type(value).__name__}>"


def _configurable() -> dict[str, Any]:
    try:
        return dict(get_config().get("configurable") or {})
    except RuntimeError:
        return {}


def _actor(agent_id: str, configurable: dict[str, Any] | None = None) -> tuple[str, int | None]:
    scope = current_tool_scope()
    if scope is not None:
        return scope
    if configurable is None:
        configurable = _configurable()
    resolved_agent = str(configurable.get("agent_id") or agent_id)
    raw_user = configurable.get("user")
    user_id: int | None = None
    try:
        if raw_user is not None:
            user_id = int(raw_user)
    except (TypeError, ValueError):
        user_id = None
    return resolved_agent, user_id


class ToolAuditMiddleware(AgentMiddleware[Any, Any]):
    """Record one audit row per sensitive tool call (no raw args/results)."""

    def __init__(self, *, audit_repo: AuditWriter, agent_id: str = "") -> None:
        super().__init__()
        self._audit = audit_repo
        self._agent_id = agent_id

    def _payload(
        self,
        request: ToolCallRequest,
        *,
        status: str,
        duration_ms: int,
        error_type: str = "",
    ) -> tuple[str, str, str] | None:
        """Return ``(action, target, body)`` for one audit row."""
        tool_call = request.tool_call
        name = str(tool_call.get("name") or "").rsplit("/", 1)[-1]
        if name not in APP_TOOL_RISKS:
            generic = self._generic_payload(
                name,
                tool_call.get("args"),
                status=status,
                duration_ms=duration_ms,
                error_type=error_type,
            )
            return None if generic is None else ("agent.tool", name, generic)
        raw_args = tool_call.get("args")
        args = dict(raw_args) if isinstance(raw_args, Mapping) else {}
        app_id = args.get("app_id")
        configurable = _configurable()
        resolved_agent, user_id = _actor(self._agent_id, configurable)
        scope = current_tool_context()
        config_source = str(configurable.get("octop_source") or "").strip()
        config_session = str(configurable.get("session_key") or "").strip()
        source = (
            scope.source.strip() if scope is not None and scope.source.strip() else config_source
        )
        session_key = (
            scope.session_key.strip()
            if scope is not None and scope.session_key.strip()
            else config_session
        )
        identity_verified = bool(scope and scope.identity_verified) or bool(
            configurable.get("octop_identity_verified")
        )
        owner_verified = bool(scope and scope.owner_verified) or bool(
            configurable.get("octop_owner_verified")
        )
        chat_type = (
            scope.chat_type
            if scope is not None and scope.chat_type.strip()
            else str(configurable.get("octop_chat_type") or "")
        )
        sender_id = (
            scope.sender_id
            if scope is not None and scope.sender_id.strip()
            else str(configurable.get("octop_sender_id") or "")
        )
        account_key = (
            scope.account_key
            if scope is not None and scope.account_key.strip()
            else str(configurable.get("octop_account_key") or "")
        )
        fingerprint = hashlib.sha256(
            json.dumps(_sanitize(args), ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        payload = {
            "tool": name,
            "risk": APP_TOOL_RISKS[name],
            "group": APP_TOOL_CATEGORIES.get(name, ""),
            # HITL tier, not the per-call outcome: argument-conditional
            # ``when`` predicates can still skip the card for a call that
            # stays in this set.
            "hitl_required": name in APP_HITL_TOOL_NAMES,
            "agent_id": resolved_agent,
            "user_id": user_id,
            "app_id": str(app_id) if isinstance(app_id, str) else "",
            "source": source,
            "session_key_present": bool(session_key),
            "identity_verified": identity_verified,
            "owner_verified": owner_verified,
            "chat_type": chat_type,
            "sender_id": sender_id,
            "account_key": account_key,
            "arg_keys": sorted(str(key) for key in args),
            "args_sha256": fingerprint,
            "status": status,
            "duration_ms": duration_ms,
        }
        if error_type:
            payload["error_type"] = error_type
        target = str(app_id) if isinstance(app_id, str) and app_id else name
        return (
            "miniapp.agent_tool",
            target,
            json.dumps(payload, ensure_ascii=False, sort_keys=True),
        )

    def _generic_payload(
        self,
        name: str,
        raw_args: object,
        *,
        status: str,
        duration_ms: int,
        error_type: str = "",
    ) -> str | None:
        """Audit shell/file/API tools without storing raw arguments."""
        args = dict(raw_args) if isinstance(raw_args, Mapping) else {}
        if name not in _GENERIC_AUDIT_TOOLS and not any(
            key in args for key in ("command", "cmd", "file_path")
        ):
            return None
        configurable = _configurable()
        resolved_agent, user_id = _actor(self._agent_id, configurable)
        scope = current_tool_context()
        source = (
            scope.source.strip() if scope is not None and scope.source.strip() else ""
        ) or str(configurable.get("octop_source") or "").strip()
        fingerprint = hashlib.sha256(
            json.dumps(_sanitize(args), ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        payload: dict[str, Any] = {
            "tool": name,
            "agent_id": resolved_agent,
            "user_id": user_id,
            "source": source,
            "session_key_present": bool(configurable.get("session_key")),
            "arg_keys": sorted(str(key) for key in args),
            "args_sha256": fingerprint,
            "status": status,
            "duration_ms": duration_ms,
        }
        command = args.get("command") or args.get("cmd")
        if isinstance(command, str) and command:
            payload["command_head"] = _redact_command(command)
        method = args.get("method")
        path = args.get("path")
        if isinstance(method, str) and isinstance(path, str):
            payload["method"] = method.upper()
            payload["path"] = _safe_path(path)
        else:
            file_path = args.get("file_path") or args.get("path")
            if isinstance(file_path, str) and file_path:
                payload["path"] = _safe_path(file_path)
        if error_type:
            payload["error_type"] = error_type
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

    def _im_denial(self, request: ToolCallRequest) -> ToolMessage | None:
        """Return a localized error when an IM sender may not use this tool."""
        tool_call = request.tool_call
        name = str(tool_call.get("name") or "").rsplit("/", 1)[-1]
        if name not in APP_TOOL_RISKS:
            return None
        configurable = _configurable()
        scope = current_tool_context()
        source = (
            scope.source
            if scope is not None and scope.source.strip()
            else str(configurable.get("octop_source") or "")
        )
        chat_type = (
            scope.chat_type
            if scope is not None and scope.chat_type.strip()
            else str(configurable.get("octop_chat_type") or "")
        )
        owner_verified = bool(scope and scope.owner_verified) or bool(
            configurable.get("octop_owner_verified")
        )
        locale = str(configurable.get("octop_locale") or "zh")
        message = im_tool_denial(
            name,
            source=source,
            chat_type=chat_type,
            owner_verified=owner_verified,
            locale=locale,
        )
        if message is None:
            return None
        return ToolMessage(
            content=message,
            tool_call_id=str(tool_call.get("id") or ""),
            name=name,
            status="error",
        )

    def _write(
        self,
        request: ToolCallRequest,
        *,
        status: str,
        started: float,
        error_type: str = "",
    ) -> None:
        try:
            payload = self._payload(
                request,
                status=status,
                duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                error_type=error_type,
            )
            if payload is None:
                return
            action, target, body = payload
            resolved_agent, user_id = _actor(self._agent_id)
            actor = f"user:{user_id}" if user_id is not None else f"agent:{resolved_agent}"
            self._audit.write(
                actor=actor,
                action=action,
                target=target,
                payload=body,
            )
        except Exception:  # noqa: BLE001 - audit must never break the tool
            logger.warning("tool audit write failed", exc_info=True)

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        started = time.monotonic()
        denied = self._im_denial(request)
        if denied is not None:
            self._write(request, status="denied", started=started, error_type="ImToolDenied")
            return denied
        try:
            result = handler(request)
        except Exception as exc:
            self._write(request, status="exception", started=started, error_type=type(exc).__name__)
            raise
        status = "error" if isinstance(result, ToolMessage) and result.status == "error" else "ok"
        self._write(request, status=status, started=started)
        return result

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        started = time.monotonic()
        denied = self._im_denial(request)
        if denied is not None:
            self._write(request, status="denied", started=started, error_type="ImToolDenied")
            return denied
        try:
            result = await handler(request)
        except Exception as exc:
            self._write(request, status="exception", started=started, error_type=type(exc).__name__)
            raise
        status = "error" if isinstance(result, ToolMessage) and result.status == "error" else "ok"
        self._write(request, status=status, started=started)
        return result


__all__ = ["ToolAuditMiddleware"]
