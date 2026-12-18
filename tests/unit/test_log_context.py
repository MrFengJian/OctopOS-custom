"""Structured logging context and redaction tests."""

from __future__ import annotations

import logging

from octop.infra.log_context import (
    current_log_context,
    current_trace_id,
    log_context,
    push_log_context,
    redact_log_text,
    reset_log_context,
    set_log_instance_id,
    trace_scope,
)
from octop.infra.server import _OctopLogFormatter


def test_trace_and_turn_context_propagate_and_reset() -> None:
    assert current_trace_id() == ""
    with trace_scope("trace-123") as trace_id:
        assert trace_id == "trace-123"
        assert current_trace_id() == "trace-123"
        with log_context(agent_id="a1", thread_id="t1"):
            ctx = current_log_context()
            assert ctx["trace_id"] == "trace-123"
            assert ctx["agent_id"] == "a1"
            assert ctx["thread_id"] == "t1"
        assert "agent_id" not in current_log_context()
    assert current_trace_id() == ""


def test_push_and_reset_context_tokens() -> None:
    set_log_instance_id("")
    tokens = push_log_context(agent_id="a2", thread_id="t2")
    try:
        assert current_log_context()["agent_id"] == "a2"
        assert current_log_context()["thread_id"] == "t2"
    finally:
        reset_log_context(tokens)
    assert current_log_context() == {}


def test_redact_log_text_masks_secrets() -> None:
    text = (
        "GET /api/x?access_token=abc123&password=hunter2 "
        "Authorization: Bearer eyJhbGciOi.secret.token "
        "api_key=sk-1234567890abcdef"
    )
    redacted = redact_log_text(text)
    assert "abc123" not in redacted
    assert "hunter2" not in redacted
    assert "eyJhbGciOi" not in redacted
    assert "sk-1234567890abcdef" not in redacted
    assert "[REDACTED]" in redacted
    assert redact_log_text("normal info message agent=abc") == "normal info message agent=abc"


def test_formatter_appends_context_and_redacts() -> None:
    formatter = _OctopLogFormatter("%(levelname)s %(message)s")
    record = logging.LogRecord(
        "octop.test",
        logging.WARNING,
        __file__,
        1,
        "token=%s",
        ("secret-value",),
        None,
    )
    with log_context(trace_id="tr_test", instance_id="inst-1", agent_id="a1", thread_id="t1"):
        line = formatter.format(record)
    assert "secret-value" not in line
    assert "token=[REDACTED]" in line
    assert "trace=tr_test" in line
    assert "instance=inst-1" in line
    assert "agent=a1" in line
    assert "thread=t1" in line
