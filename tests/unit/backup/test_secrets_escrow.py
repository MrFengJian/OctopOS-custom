"""Encrypted secrets escrow export/import and credential decrypt verification."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from octop.infra.backup.secrets_escrow import (
    export_secrets_bundle,
    import_secrets_bundle,
    verify_decryptable_credentials,
)
from octop.infra.connectors.crypto import decrypt_credentials, encrypt_credentials
from octop.infra.crypto.fernet import PURPOSE_PROVIDER
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.connectors import ConnectorRepo
from octop.infra.db.repos.secrets import SecretRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.errors import OctopError


def test_export_import_restores_decryptable_connector_credentials(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    secret_repo = SecretRepo(pool)
    secret_repo.set("jwt", b"jwt-secret-value")
    blob = encrypt_credentials(secret_repo, {"api_key": "secret-token"})
    uid = UserRepo(pool).create(username="escrow-user", password_hash="x", role="user")
    ConnectorRepo(pool).create(
        instance_id="conn-1",
        user_id=uid,
        kind="custom-mcp",
        display_name="demo",
        mcp_server_name="demo",
    )
    ConnectorRepo(pool).upsert_credentials(instance_id="conn-1", blob=blob)
    # Force purpose key generation as well.
    from octop.infra.crypto.fernet import encrypt_str

    encrypt_str(secret_repo, PURPOSE_PROVIDER, "provider-key")

    bundle = tmp_path / "secrets.escrow.json"
    exported = export_secrets_bundle(pool, bundle, "correct horse battery staple")
    assert exported >= 3
    if os.name == "posix":
        assert bundle.stat().st_mode & 0o777 == 0o600

    # Simulate disaster recovery: the business dump has the connector blob but
    # the secrets table is empty and a new JWT secret was seeded on restore.
    with pool.transaction() as conn:
        conn.execute("DELETE FROM secrets")
    secret_repo.set("jwt", b"new-ephemeral-jwt")
    assert verify_decryptable_credentials(pool)["connector_credentials_failed"] == 1

    imported = import_secrets_bundle(pool, bundle, "correct horse battery staple")
    assert imported == exported
    assert secret_repo.get("jwt") == b"jwt-secret-value"
    report = verify_decryptable_credentials(pool)
    assert report["connector_credentials_checked"] == 1
    assert report["connector_credentials_failed"] == 0
    row = ConnectorRepo(pool).get("conn-1")
    assert row is not None and row.credential_blob is not None
    assert decrypt_credentials(secret_repo, row.credential_blob) == {"api_key": "secret-token"}
    pool.close()


def test_wrong_passphrase_rejected(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    SecretRepo(pool).set("jwt", b"jwt-secret")
    bundle = tmp_path / "secrets.escrow.json"
    export_secrets_bundle(pool, bundle, "pass-one")
    with pytest.raises(OctopError) as exc:
        import_secrets_bundle(pool, bundle, "pass-two")
    assert exc.value.code.value == "SLASH_BAD_ARGS"
    assert "decrypt" in exc.value.message
    pool.close()


def test_malformed_bundle_rejected(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    bundle = tmp_path / "bad.json"
    bundle.write_text('{"format": "octop-secrets-escrow", "version": 1}', encoding="utf-8")
    with pytest.raises(OctopError):
        import_secrets_bundle(pool, bundle, "x")
    pool.close()


def test_replace_option_replaces_secrets(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    secret_repo = SecretRepo(pool)
    secret_repo.set("jwt", b"old-jwt")
    bundle = tmp_path / "secrets.escrow.json"
    export_secrets_bundle(pool, bundle, "pw")
    secret_repo.set("jwt", b"new-jwt")
    secret_repo.set("extra", b"extra")
    import_secrets_bundle(pool, bundle, "pw", replace=True)
    assert secret_repo.get("jwt") == b"old-jwt"
    assert secret_repo.get("extra") is None
    pool.close()
