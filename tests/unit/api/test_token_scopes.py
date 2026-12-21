"""Token scope allowlists: platform / app / guest."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from octop.api.deps import (
    _check_app_scope,
    _check_apps_scope,
    _check_guest_scope,
    _check_oauth_consent_scope,
    _check_oauth_scope,
    is_jwt_exempt_path,
    resolve_user_from_token,
)
from octop.config import OctopConfig
from octop.infra.auth.tokens import sign_token
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.services import build_shared_services
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.users.manager import UserManager
from octop.infra.utils.paths import PathLayout

_SECRET = b"k" * 32


def _server(tmp_path: Path):
    db = SqlitePool(tmp_path / "octop.db")
    run_migrations(db)
    services = build_shared_services(db=db, paths=PathLayout(tmp_path), config=OctopConfig())
    services.secret_repo.set("jwt", _SECRET)
    member_id = services.user_repo.create(username="alice", password_hash="h", role="user")
    guest_id = services.user_repo.create(
        username="guest_1",
        password_hash=None,
        role="user",
        kind="guest",
    )
    manager = UserManager(services)
    return SimpleNamespace(services=services, user_manager=manager), member_id, guest_id


def _token(user_id: int, username: str, **extra: object) -> str:
    return sign_token(
        _SECRET,
        sub=user_id,
        uname=username,
        role="user",
        ttl_seconds=600,
        extra=extra,
    )


def test_app_scope_guest_bootstrap_is_narrower() -> None:
    payload = {"scope": "app", "sub": 2, "app_id": "app1", "kind": "guest"}
    _check_app_scope(payload, method="GET", path="/api/auth/me")
    _check_app_scope(payload, method="GET", path="/api/apps/app1/rows")

    with pytest.raises(OctopError) as prefs:
        _check_app_scope(payload, method="GET", path="/api/preferences")
    assert prefs.value.code is ErrorCode.APP_SCOPE_FORBIDDEN

    with pytest.raises(OctopError) as notifications:
        _check_app_scope(payload, method="GET", path="/api/notifications")
    assert notifications.value.code is ErrorCode.APP_SCOPE_FORBIDDEN


def test_guest_scope_only_allows_portal_and_bootstrap() -> None:
    payload = {"scope": "guest", "sub": 2, "kind": "guest"}
    _check_guest_scope(payload, method="GET", path="/api/guest/apps")
    _check_guest_scope(payload, method="POST", path="/api/guest/session/refresh")
    _check_guest_scope(payload, method="GET", path="/api/auth/me")

    with pytest.raises(OctopError) as app:
        _check_guest_scope(payload, method="GET", path="/api/apps/app1")
    assert app.value.code is ErrorCode.GUEST_SCOPE_FORBIDDEN

    with pytest.raises(OctopError) as platform:
        _check_guest_scope(payload, method="GET", path="/api/agents")
    assert platform.value.code is ErrorCode.GUEST_SCOPE_FORBIDDEN


def test_apps_scope_allows_readonly_miniapps_and_bootstrap() -> None:
    payload = {"scope": "apps", "sub": 2, "kind": "member"}
    app_id = "app_abcdef"
    _check_apps_scope(payload, method="GET", path="/api/apps")
    _check_apps_scope(payload, method="GET", path=f"/api/apps/{app_id}")
    _check_apps_scope(payload, method="GET", path=f"/api/apps/{app_id}/html")
    _check_apps_scope(payload, method="GET", path=f"/api/apps/{app_id}/preview")
    _check_apps_scope(payload, method="GET", path=f"/api/apps/{app_id}/rows")
    _check_apps_scope(payload, method="GET", path=f"/api/apps/{app_id}/aggregate")
    _check_apps_scope(payload, method="POST", path=f"/api/apps/{app_id}/rows/query")
    _check_apps_scope(payload, method="POST", path=f"/api/apps/{app_id}/aggregate/query")
    _check_apps_scope(payload, method="GET", path=f"/api/apps/{app_id}/assets/icon.png")
    _check_apps_scope(payload, method="GET", path=f"/api/apps/{app_id}/data-version")
    _check_apps_scope(payload, method="GET", path=f"/api/apps/{app_id}/events")
    _check_apps_scope(payload, method="GET", path="/api/auth/me")
    _check_apps_scope(payload, method="GET", path="/api/agents")
    _check_apps_scope(payload, method="GET", path="/api/workspaces")

    for method, path in (
        ("POST", f"/api/apps/{app_id}/rows"),
        ("POST", f"/api/apps/{app_id}/rows/batch"),
        ("PATCH", f"/api/apps/{app_id}/rows/row_1"),
        ("DELETE", f"/api/apps/{app_id}/rows/row_1"),
        ("POST", f"/api/apps/{app_id}/generate"),
        ("PUT", f"/api/apps/{app_id}/capabilities"),
        ("DELETE", f"/api/apps/{app_id}"),
        ("POST", "/api/apps/restore"),
        ("GET", f"/api/apps/{app_id}/backup"),
        ("GET", f"/api/apps/{app_id}/export"),
        ("GET", f"/api/apps/{app_id}/shares"),
        ("GET", f"/api/apps/{app_id}/schedules"),
        ("GET", f"/api/apps/{app_id}/files"),
        ("GET", "/api/apps/templates"),
    ):
        with pytest.raises(OctopError) as denied:
            _check_apps_scope(payload, method=method, path=path)
        assert denied.value.code is ErrorCode.FORBIDDEN

    with pytest.raises(OctopError) as providers:
        _check_apps_scope(payload, method="GET", path="/api/providers")
    assert providers.value.code is ErrorCode.FORBIDDEN

    for path in ("/api/boards", "/api/agents/ag1/threads", "/api/bridge/connections"):
        with pytest.raises(OctopError) as bootstrap:
            _check_apps_scope(payload, method="GET", path=path)
        assert bootstrap.value.code is ErrorCode.FORBIDDEN

    with pytest.raises(OctopError) as write:
        _check_apps_scope(payload, method="POST", path="/api/agents")
    assert write.value.code is ErrorCode.FORBIDDEN

    for path in (
        "/api/apps/../providers",
        "/api/apps//app_abcdef",
        "/api/apps/./app_abcdef",
    ):
        with pytest.raises(OctopError) as traversal:
            _check_apps_scope(payload, method="GET", path=path)
        assert traversal.value.code is ErrorCode.FORBIDDEN


def test_oauth_scope_only_allows_mcp_paths() -> None:
    payload = {"scope": "oauth", "sub": 2}
    _check_oauth_scope(payload, path="/api/mcp/miniapps")
    _check_oauth_scope(payload, path="/api/mcp/miniapps/")

    with pytest.raises(OctopError) as agent_mcp:
        _check_oauth_scope(payload, path="/api/mcp/agents")
    assert agent_mcp.value.code is ErrorCode.FORBIDDEN

    with pytest.raises(OctopError) as sibling:
        _check_oauth_scope(payload, path="/api/mcp/miniapps/extra")
    assert sibling.value.code is ErrorCode.FORBIDDEN

    with pytest.raises(OctopError) as apps:
        _check_oauth_scope(payload, path="/api/apps")
    assert apps.value.code is ErrorCode.FORBIDDEN


def test_oauth_consent_scope_only_allows_authorize_decision() -> None:
    payload = {"scope": "oauth_consent", "sub": 2}
    _check_oauth_consent_scope(payload, method="POST", path="/api/oauth/authorize")

    for method, path in (
        ("GET", "/api/oauth/authorize"),
        ("POST", "/api/oauth/consent-session"),
        ("POST", "/api/auth/me"),
        ("POST", "/api/mcp/miniapps"),
    ):
        with pytest.raises(OctopError) as denied:
            _check_oauth_consent_scope(payload, method=method, path=path)
        assert denied.value.code is ErrorCode.FORBIDDEN


def test_new_join_routes_are_jwt_exempt() -> None:
    assert is_jwt_exempt_path("/api/apps/join/preview")
    assert is_jwt_exempt_path("/api/apps/join/redeem")
    assert is_jwt_exempt_path("/api/apps/invites/preview")
    assert is_jwt_exempt_path("/api/apps/invites/redeem")
    assert is_jwt_exempt_path("/api/guest/session/refresh")
    assert is_jwt_exempt_path("/api/auth/app-access/portal/preview")
    assert is_jwt_exempt_path("/api/auth/app-access/portal/exchange")
    assert is_jwt_exempt_path("/api/mcp/miniapps")
    assert not is_jwt_exempt_path("/api/guest/apps")


async def test_resolve_user_from_token_returns_guest_and_member(tmp_path: Path) -> None:
    server, member_id, guest_id = _server(tmp_path)
    await server.user_manager.boot()

    member = resolve_user_from_token(server, _token(member_id, "alice"), path="/api/agents")
    assert member.id == member_id
    assert member.kind == "member"

    guest = resolve_user_from_token(
        server,
        _token(guest_id, "guest_1", scope="guest", kind="guest"),
        path="/api/guest/apps",
    )
    assert guest.id == guest_id
    assert guest.kind == "guest"

    with pytest.raises(OctopError) as forbidden:
        resolve_user_from_token(
            server,
            _token(guest_id, "guest_1", scope="guest", kind="guest"),
            path="/api/agents",
        )
    assert forbidden.value.code is ErrorCode.GUEST_SCOPE_FORBIDDEN

    apps = resolve_user_from_token(
        server,
        _token(member_id, "alice", scope="apps", kind="member"),
        path="/api/apps",
    )
    assert apps.id == member_id
    with pytest.raises(OctopError) as apps_forbidden:
        resolve_user_from_token(
            server,
            _token(member_id, "alice", scope="apps", kind="member"),
            path="/api/providers",
        )
    assert apps_forbidden.value.code is ErrorCode.FORBIDDEN

    oauth = resolve_user_from_token(
        server,
        _token(member_id, "alice", scope="oauth", oauth_scope="miniapp.read"),
        path="/api/mcp/miniapps",
    )
    assert oauth.id == member_id
    with pytest.raises(OctopError) as oauth_forbidden:
        resolve_user_from_token(
            server,
            _token(member_id, "alice", scope="oauth", oauth_scope="miniapp.read"),
            path="/api/apps",
        )
    assert oauth_forbidden.value.code is ErrorCode.FORBIDDEN

    with pytest.raises(OctopError) as oauth_agent_forbidden:
        resolve_user_from_token(
            server,
            _token(member_id, "alice", scope="oauth", oauth_scope="miniapp.read"),
            path="/api/mcp/agents",
        )
    assert oauth_agent_forbidden.value.code is ErrorCode.FORBIDDEN
