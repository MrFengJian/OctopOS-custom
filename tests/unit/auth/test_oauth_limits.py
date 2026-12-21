"""Unit tests for the OAuth public endpoint rate limiter."""

from __future__ import annotations

import pytest

from octop.infra.oauth import limits


@pytest.fixture(autouse=True)
def _reset_limits() -> None:
    limits.reset_for_tests()
    yield
    limits.reset_for_tests()


def test_registration_quota_is_per_ip_and_recovers_after_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(limits, "REGISTER_LIMIT_PER_HOUR", 2)
    limits.check_oauth_rate_limit("register", "203.0.113.1", now=100.0)
    limits.check_oauth_rate_limit("register", "203.0.113.1", now=101.0)
    with pytest.raises(limits.OAuthRateLimited) as exc:
        limits.check_oauth_rate_limit("register", "203.0.113.1", now=102.0)
    assert exc.value.retry_after > 0

    # Another IP has its own bucket.
    limits.check_oauth_rate_limit("register", "203.0.113.2", now=102.0)
    # Once the one-hour window rolls past the old calls, the first IP recovers.
    limits.check_oauth_rate_limit("register", "203.0.113.1", now=3702.0)


def test_token_and_revoke_have_separate_buckets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(limits, "TOKEN_LIMIT_PER_MINUTE", 1)
    monkeypatch.setattr(limits, "REVOKE_LIMIT_PER_MINUTE", 1)
    limits.check_oauth_rate_limit("token", "ip", now=0.0)
    limits.check_oauth_rate_limit("revoke", "ip", now=0.0)
    with pytest.raises(limits.OAuthRateLimited):
        limits.check_oauth_rate_limit("token", "ip", now=1.0)
    with pytest.raises(limits.OAuthRateLimited):
        limits.check_oauth_rate_limit("revoke", "ip", now=1.0)
