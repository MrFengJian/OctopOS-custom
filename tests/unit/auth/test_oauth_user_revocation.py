"""Offline CLI password/disable paths revoke OAuth refresh-token families."""

from __future__ import annotations

import time
from pathlib import Path

from octop.cli.support.db import open_cli_services
from octop.cli.support.offline_ops import (
    create_user_offline,
    disable_user_offline,
    set_user_password_offline,
)

REDIRECT_URI = "https://connector.workbuddy.cn/oauth/callback"
RESOURCE = "https://octop.test/api/mcp/miniapps"


def _seed_family(services, *, user_id: int, token_hash: str, family_id: str) -> None:
    if services.oauth_repo.get_client("oac_test") is None:
        services.oauth_repo.create_client(
            client_id="oac_test",
            client_name="WorkBuddy Connector",
            client_secret_hash=None,
            redirect_uris=[REDIRECT_URI],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="none",
            scope="miniapp.read",
        )
    services.oauth_repo.create_refresh(
        token_hash=token_hash,
        family_id=family_id,
        client_id="oac_test",
        user_id=user_id,
        scope="miniapp.read",
        resource=RESOURCE,
        password_version=0,
        mfa_version=0,
        expires_at=int(time.time()) + 3600,
    )


def test_offline_password_and_disable_revoke_oauth_families(tmp_path: Path) -> None:
    home = tmp_path / "home"
    created = create_user_offline(
        username="alice",
        password="TestPass12",
        role="user",
        home=home,
    )
    with open_cli_services(home) as svc:
        _seed_family(svc, user_id=created["id"], token_hash="h-pw", family_id="fam-pw")
        assert svc.oauth_repo.family_is_active("fam-pw")

    set_user_password_offline("alice", "NewPass12", home=home)
    with open_cli_services(home) as svc:
        assert not svc.oauth_repo.family_is_active("fam-pw")
        _seed_family(
            svc,
            user_id=created["id"],
            token_hash="h-disable",
            family_id="fam-disable",
        )
        assert svc.oauth_repo.family_is_active("fam-disable")

    disable_user_offline("alice", home=home)
    with open_cli_services(home) as svc:
        assert not svc.oauth_repo.family_is_active("fam-disable")
