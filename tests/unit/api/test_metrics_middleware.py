"""Metrics auth token and HTTP route-label normalization."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from octop.api.middleware import metrics as metrics_middleware
from octop.infra.metrics_auth import is_metrics_token_request, metrics_token_matches


def test_metrics_token_matches_requires_configured_token(monkeypatch: Any) -> None:
    monkeypatch.delenv("OCTOP_METRICS_TOKEN", raising=False)
    assert metrics_token_matches("anything") is False

    monkeypatch.setenv("OCTOP_METRICS_TOKEN", "s3cret-token")
    assert metrics_token_matches("s3cret-token") is True
    assert metrics_token_matches("wrong-token") is False
    assert metrics_token_matches(None) is False


def test_is_metrics_token_request_only_for_prometheus_get(monkeypatch: Any) -> None:
    monkeypatch.setenv("OCTOP_METRICS_TOKEN", "s3cret-token")

    def request(method: str, path: str, auth: str = "Bearer s3cret-token") -> Any:
        return SimpleNamespace(
            method=method,
            url=SimpleNamespace(path=path),
            headers={"authorization": auth},
        )

    path = "/api/admin/metrics/prometheus"
    assert is_metrics_token_request(request("GET", path)) is True
    assert is_metrics_token_request(request("POST", path)) is False
    assert is_metrics_token_request(request("GET", "/api/admin/metrics")) is False
    assert is_metrics_token_request(request("GET", path, auth="Bearer wrong")) is False
    assert is_metrics_token_request(request("GET", path, auth="Basic abc")) is False


def test_route_template_prefers_matched_route_and_folds_unmatched_paths() -> None:
    matched = SimpleNamespace(path="/api/agents/{agent_id}/threads")
    assert (
        metrics_middleware._route_template(
            {
                "path": "/api/agents/abc/threads",
                "route": matched,
                "path_params": {"agent_id": "abc"},
            }
        )
        == "/api/agents/{agent_id}/threads"
    )
    assert (
        metrics_middleware._route_template(
            {
                "path": "/api/health/live",
                "route": SimpleNamespace(path="/live"),
                "path_params": {},
            }
        )
        == "/api/health/live"
    )
    assert (
        metrics_middleware._route_template(
            {"path": f"/api/unknown-{uuid4().hex}/random", "route": None, "path_params": None}
        )
        == "unmatched"
    )


def test_http_metrics_middleware_uses_route_template(monkeypatch: Any) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        metrics_middleware,
        "record_http_request",
        lambda **kwargs: calls.append(kwargs),
    )
    app = FastAPI()
    metrics_middleware.install(app)

    @app.get("/api/agents/{agent_id}/threads")
    async def threads(agent_id: str) -> dict[str, str]:
        return {"agent_id": agent_id}

    client = TestClient(app)
    assert client.get("/api/agents/a1/threads").status_code == 200
    assert client.get(f"/api/does-not-exist-{uuid4().hex}").status_code == 404
    assert [call["route"] for call in calls] == [
        "/api/agents/{agent_id}/threads",
        "unmatched",
    ]
