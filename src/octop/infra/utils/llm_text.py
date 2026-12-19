"""Shared helpers for one-shot LangChain LLM calls.

Used by chat polish, proactive care (memory), and SkillHub expert
manifest generation so text extraction and invoke timing stay consistent.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

_THINKING_RE = re.compile(
    r"<(?:think|thinking)>[\s\S]*?</(?:think|thinking)>\s*",
    re.IGNORECASE,
)
_THINKING_CAPTURE_RE = re.compile(
    r"<(?:think|thinking)>([\s\S]*?)</(?:think|thinking)>\s*",
    re.IGNORECASE,
)
_THINKING_OPEN_RE = re.compile(r"<(?:think|thinking)>", re.IGNORECASE)
_THINKING_CLOSE_RE = re.compile(r"</(?:think|thinking)>", re.IGNORECASE)

DEFAULT_THINKING_TEMPLATE = "💭 Thinking: {content}"


def strip_thinking(text: str) -> str:
    """Remove tagged or malformed thinking prefixes from model output.

    Some OpenAI-compatible model routers return reasoning in ordinary
    ``content`` and only emit the closing ``</think>`` marker.  Treat a
    closing marker that appears before any opening marker as the boundary
    between the hidden prefix and the user-visible answer.
    """
    cleaned = _THINKING_RE.sub("", text)

    while True:
        close_match = _THINKING_CLOSE_RE.search(cleaned)
        if close_match is None:
            break
        open_match = _THINKING_OPEN_RE.search(cleaned)
        if open_match is not None and open_match.start() < close_match.start():
            break
        cleaned = cleaned[close_match.end() :]

    open_match = _THINKING_OPEN_RE.search(cleaned)
    if open_match is not None:
        cleaned = cleaned[: open_match.start()]
    return cleaned.strip()


_INTERNAL_PAYLOAD_KEYS = frozenset({"matches"})


def _leading_json_end(text: str) -> int:
    """Return the index just past a leading balanced JSON object, or -1."""
    depth = 0
    in_string = False
    escaped = False
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index + 1
    return -1


def strip_internal_payloads(text: str) -> str:
    """Drop internal JSON envelopes that must never reach an end user.

    Memory retention compares a saved atom with USER.md/MEMORY.md through an
    auxiliary LLM. Its ``{"matches": [...]}`` output can leak into the main
    stream; strip a leading envelope before channel delivery.
    """
    stripped = (text or "").lstrip()
    if not stripped.startswith("{"):
        return text
    end = _leading_json_end(stripped)
    if end < 0:
        return text
    try:
        payload = json.loads(stripped[:end])
    except (ValueError, TypeError):
        return text
    if not isinstance(payload, dict) or not (_INTERNAL_PAYLOAD_KEYS & payload.keys()):
        return text
    matches = payload.get("matches")
    if not isinstance(matches, list):
        return text
    # Require the memory-retention row shape so a legitimate user-requested
    # ``{"matches": ...}`` answer is not mistaken for the internal envelope.
    if matches and not all(
        isinstance(row, dict) and "atom_id" in row and "relation" in row for row in matches
    ):
        return text
    return stripped[end:].lstrip()


def prepare_channel_text(
    text: str,
    *,
    show_thinking: bool = False,
    thinking_template: str = DEFAULT_THINKING_TEMPLATE,
) -> str:
    """Format or strip embedded thinking tags for IM channel delivery.

    Mirrors octop-gateway ``BaseChannel._clean_output`` but also handles
    ``<thinking>`` tags and orphan closing markers. Used for both inbound
    reply cleaning and proactive ``push_text`` (team wrap-up, cron, …).
    """
    if not text:
        return ""
    if not show_thinking:
        return strip_internal_payloads(strip_thinking(text))

    def _format_block(match: re.Match[str]) -> str:
        content = match.group(1).strip()
        if not content:
            return ""
        try:
            formatted = thinking_template.format(content=content)
        except (KeyError, IndexError, ValueError):
            formatted = f"{content}"
        return f"{formatted}\n\n"

    formatted = _THINKING_CAPTURE_RE.sub(_format_block, text)
    # Drop malformed leftovers so raw tags never reach the user.
    return strip_internal_payloads(strip_thinking(formatted))


_MD_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s*")
_MD_QUOTE_RE = re.compile(r"^\s{0,3}>\s?")
_MD_TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")
_MD_RULE_RE = re.compile(r"^\s*[-*_]{3,}\s*$")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_PLAIN_TEXT_CHANNELS = frozenset({"weixin", "qq"})


def format_channel_text(text: str, channel_type: str) -> str:
    """Make model Markdown readable on plain-text IM transports.

    WeChat iLink and QQ send text items verbatim, so ``##``/``**``/tables
    otherwise reach the user as raw markup. Other channels keep Markdown.
    """
    text = strip_internal_payloads(text)
    if not text or channel_type.strip().lower() not in _PLAIN_TEXT_CHANNELS:
        return text

    lines: list[str] = []
    in_code = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            lines.append(line.rstrip())
            continue
        if _MD_TABLE_SEPARATOR_RE.match(stripped) or _MD_RULE_RE.match(stripped):
            continue
        cleaned = _MD_HEADING_RE.sub("", line)
        cleaned = _MD_QUOTE_RE.sub("", cleaned)
        if cleaned.strip().startswith("|") and cleaned.strip().endswith("|"):
            cells = [cell.strip() for cell in cleaned.strip().strip("|").split("|")]
            cleaned = " · ".join(cell for cell in cells if cell)
        cleaned = _MD_LINK_RE.sub(lambda match: f"{match.group(1)} ({match.group(2)})", cleaned)
        cleaned = cleaned.replace("**", "").replace("__", "").replace("`", "")
        lines.append(cleaned.rstrip())

    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _tagged_thinking(raw: str) -> list[str]:
    """Paired ``<think>`` blocks plus an orphan closing-marker prefix."""
    parts: list[str] = []
    for match in _THINKING_CAPTURE_RE.finditer(raw):
        text = match.group(1).strip()
        if text and text not in parts:
            parts.append(text)
    if parts:
        return parts
    close_match = _THINKING_CLOSE_RE.search(raw)
    open_match = _THINKING_OPEN_RE.search(raw)
    if close_match is not None and (open_match is None or open_match.start() > close_match.start()):
        text = raw[: close_match.start()].strip()
        if text:
            parts.append(text)
    return parts


def llm_text_and_thinking(result: Any) -> tuple[str, str]:
    """Return ``(visible_text, thinking_text)`` from an ``ainvoke`` result.

    Reasoning may arrive as annotated content blocks (``thinking`` /
    ``reasoning``), provider ``additional_kwargs`` (DeepSeek-style
    ``reasoning_content``), or inline ``<think>`` tags. The visible text is
    exactly what :func:`llm_text_content` returns.
    """
    content = getattr(result, "content", result)
    thinking_parts: list[str] = []
    raw_parts: list[str] = []

    def add_thinking(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in thinking_parts:
            thinking_parts.append(text)

    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict):
                block_type = str(block.get("type") or "").lower()
                if block_type in ("thinking", "reasoning", "reasoning_content"):
                    add_thinking(
                        block.get("text")
                        or block.get("thinking")
                        or block.get("reasoning")
                        or block.get("content")
                    )
                    continue
                if block_type == "text":
                    raw_parts.append(str(block.get("text") or ""))
                else:
                    text = block.get("text") or block.get("content")
                    if text:
                        raw_parts.append(str(text))
            elif isinstance(block, str):
                raw_parts.append(block)
    elif isinstance(content, str):
        raw_parts.append(content)
    else:
        raw_parts.append(str(content or ""))

    additional = getattr(result, "additional_kwargs", None)
    if isinstance(additional, dict):
        for key in ("reasoning_content", "reasoning", "thinking"):
            value = additional.get(key)
            if isinstance(value, str):
                add_thinking(value)

    raw_text = "".join(raw_parts)
    for text in _tagged_thinking(raw_text):
        add_thinking(text)
    return strip_thinking(raw_text), "\n\n".join(thinking_parts).strip()


def llm_text_content(result: Any) -> str:
    """Extract plain text from a LangChain ``ainvoke`` result.

    Skips thinking/reasoning content blocks and strips ``<think>`` tags
    so callers get the user-visible response only.
    """
    return llm_text_and_thinking(result)[0]


async def ainvoke_text_with_message(
    llm: Any,
    messages: list[Any],
    *,
    timeout: float | None = 30.0,
) -> tuple[str, Any]:
    """Invoke *llm* with *messages* and return ``(stripped_text, raw_message)``."""
    coro = llm.ainvoke(messages)
    if timeout is None:
        result = await coro
    else:
        result = await asyncio.wait_for(coro, timeout=timeout)
    return llm_text_content(result), result


async def ainvoke_access_text_with_message(
    access: Any,
    prompt: str,
    *,
    system: str | None = None,
    timeout_s: float | None = 30.0,
) -> tuple[str, Any]:
    """Invoke a harness ``ModelAccess`` and return ``(text, raw_response)``.

    Production access gives us the raw message so usage metadata can be
    metered. Lightweight test doubles that only implement ``ainvoke_text``
    fall back to returning ``(text, None)``.
    """
    try:
        from octop_harness.llm.access import ModelAccess
    except Exception:  # pragma: no cover - optional dependency in reduced test envs
        ModelAccess = ()  # type: ignore[assignment,misc]
    if isinstance(access, ModelAccess):
        from octop_harness.llm.invoke_helpers import (  # noqa: PLC0415
            bind_call_options,
            build_text_messages,
            stringify_content,
        )

        messages = build_text_messages(prompt, system=system)
        model = bind_call_options(
            access.chat_model,
            response_format="text",
            timeout_s=timeout_s,
        )
        response = await model.ainvoke(messages)
        return stringify_content(getattr(response, "content", response)), response
    text = await access.ainvoke_text(prompt, system=system, timeout_s=timeout_s)
    return str(text), None


async def ainvoke_text(
    llm: Any,
    messages: list[Any],
    *,
    timeout: float | None = 30.0,
) -> str:
    """Invoke *llm* with *messages* and return stripped plain text.

    When *timeout* is set, wraps ``ainvoke`` in ``asyncio.wait_for``
    (same pattern as chat polish). Pass ``timeout=None`` to wait unbound.
    """
    text, _raw = await ainvoke_text_with_message(llm, messages, timeout=timeout)
    return text


def _next_non_space(text: str, start: int) -> int:
    idx = start
    n = len(text)
    while idx < n and text[idx].isspace():
        idx += 1
    return idx


def _is_likely_json_value_start(ch: str | None) -> bool:
    return ch is not None and len(ch) > 0 and (ch in '"[]{}tfn-' or ch.isdigit())


def repair_unescaped_json_quotes(text: str) -> str:
    """Escape unescaped inner double quotes inside JSON string values."""
    stack: list[str] = []
    in_string = False
    is_key_string = False
    expecting_key = False
    out: list[str] = []
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]
        if in_string:
            if ch == "\\":
                out.append(ch)
                if i + 1 < n:
                    out.append(text[i + 1])
                    i += 2
                    continue
                i += 1
                continue
            if ch == '"':
                next_idx = _next_non_space(text, i + 1)
                next_ch = text[next_idx] if next_idx < n else None
                if is_key_string:
                    closes = next_ch == ":"
                elif next_ch is None or next_ch in "}]":
                    closes = True
                elif next_ch == ",":
                    after_comma = _next_non_space(text, next_idx + 1)
                    closes = _is_likely_json_value_start(
                        text[after_comma] if after_comma < n else None
                    )
                else:
                    closes = False
                if closes:
                    in_string = False
                    out.append('"')
                else:
                    out.append('\\"')
                i += 1
                continue
            out.append(ch)
            i += 1
            continue

        if ch == '"':
            in_string = True
            is_key_string = bool(stack and stack[-1] == "{" and expecting_key)
            out.append(ch)
        elif ch == "{":
            stack.append("{")
            expecting_key = True
            out.append(ch)
        elif ch == "[":
            stack.append("[")
            expecting_key = False
            out.append(ch)
        elif ch in "}]":
            if stack:
                stack.pop()
            expecting_key = False
            out.append(ch)
        elif ch == ":":
            expecting_key = False
            out.append(ch)
        elif ch == ",":
            expecting_key = bool(stack and stack[-1] == "{")
            out.append(ch)
        else:
            out.append(ch)
        i += 1

    return "".join(out)


def loads_llm_json(raw: str) -> Any:
    """Parse JSON from model tool args, repairing unescaped inner quotes if needed."""
    text = raw.strip()
    try:
        return json.loads(text)
    except ValueError:
        return json.loads(repair_unescaped_json_quotes(text))
