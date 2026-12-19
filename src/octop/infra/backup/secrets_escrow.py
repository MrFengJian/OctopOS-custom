"""Encrypted offline escrow for the ``secrets`` table (DR / key recovery).

System backup archives intentionally omit the ``secrets`` table (JWT signing
key, Fernet purpose keys, OAuth/signing secrets).  Same-instance restore keeps
the live rows, but cross-instance disaster recovery needs the original keys to
decrypt credentials stored in the business dump.  This module exports those
rows under an operator passphrase using PBKDF2-HMAC-SHA256 + Fernet.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from octop.infra.backup.snapshot import capture_secrets_from_pool
from octop.infra.connectors.crypto import decrypt_credentials
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos.secrets import SecretRepo
from octop.infra.errors import ErrorCode, OctopError

SECRET_ESCROW_FORMAT = "octop-secrets-escrow"
SECRET_ESCROW_VERSION = 1
DEFAULT_KDF_ITERATIONS = 200_000
_MIN_KDF_ITERATIONS = 10_000
_MAX_KDF_ITERATIONS = 5_000_000


def _derive_key(passphrase: str, salt: bytes, iterations: int) -> bytes:
    raw = hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, iterations)
    return base64.urlsafe_b64encode(raw)


def _invalid_bundle(detail: str) -> OctopError:
    return OctopError(
        ErrorCode.SLASH_BAD_ARGS,
        f"invalid secrets escrow bundle: {detail}",
        details={"detail": detail},
    )


def export_secrets_bundle(pool: DatabasePool, dest: Path, passphrase: str) -> int:
    """Write the live ``secrets`` rows encrypted under *passphrase* to *dest*.

    Returns the number of secret rows exported.  The file is written with
    owner-only permissions (0600) when the platform supports it.
    """
    if not passphrase:
        raise OctopError(ErrorCode.SLASH_BAD_ARGS, "passphrase is required")
    rows = capture_secrets_from_pool(pool)
    plaintext = {
        "secrets": [
            {
                "k": key,
                "v": base64.b64encode(value).decode("ascii"),
                "created_at": created_at,
                "rotated_at": rotated_at,
            }
            for key, value, created_at, rotated_at in rows
        ]
    }
    salt = os.urandom(16)
    key = _derive_key(passphrase, salt, DEFAULT_KDF_ITERATIONS)
    token = Fernet(key).encrypt(json.dumps(plaintext, separators=(",", ":")).encode("utf-8"))
    envelope = {
        "format": SECRET_ESCROW_FORMAT,
        "version": SECRET_ESCROW_VERSION,
        "kdf": "pbkdf2-hmac-sha256",
        "iterations": DEFAULT_KDF_ITERATIONS,
        "salt": base64.urlsafe_b64encode(salt).decode("ascii"),
        "ciphertext": token.decode("ascii"),
    }
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".secrets-escrow-", dir=dest.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(envelope, handle, indent=2)
            handle.write("\n")
        with contextlib.suppress(OSError):
            tmp_path.chmod(0o600)
        tmp_path.replace(dest)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return len(rows)


def _decrypt_bundle(source: Path, passphrase: str) -> list[tuple[str, bytes, int, int | None]]:
    if not passphrase:
        raise OctopError(ErrorCode.SLASH_BAD_ARGS, "passphrase is required")
    try:
        envelope = json.loads(Path(source).read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise _invalid_bundle(str(exc)) from exc
    if not isinstance(envelope, dict):
        raise _invalid_bundle("must be a JSON object")
    if envelope.get("format") != SECRET_ESCROW_FORMAT:
        raise _invalid_bundle("unsupported format")
    if envelope.get("version") != SECRET_ESCROW_VERSION:
        raise _invalid_bundle("unsupported version")
    if envelope.get("kdf") != "pbkdf2-hmac-sha256":
        raise _invalid_bundle("unsupported KDF")
    raw_iterations = envelope.get("iterations")
    raw_salt = envelope.get("salt")
    raw_ciphertext = envelope.get("ciphertext")
    if (
        not isinstance(raw_iterations, int)
        or isinstance(raw_iterations, bool)
        or not isinstance(raw_salt, str)
        or not isinstance(raw_ciphertext, str)
    ):
        raise _invalid_bundle("malformed envelope")
    iterations = raw_iterations
    try:
        salt = base64.urlsafe_b64decode(raw_salt.encode("ascii"))
        token = raw_ciphertext.encode("ascii")
    except (ValueError, UnicodeEncodeError) as exc:
        raise _invalid_bundle("malformed envelope") from exc
    if iterations < _MIN_KDF_ITERATIONS or iterations > _MAX_KDF_ITERATIONS:
        raise _invalid_bundle("invalid KDF iterations")
    if len(salt) < 16 or not token:
        raise _invalid_bundle("missing salt or ciphertext")
    key = _derive_key(passphrase, salt, iterations)
    try:
        raw = Fernet(key).decrypt(token)
    except (InvalidToken, ValueError) as exc:
        raise OctopError(
            ErrorCode.SLASH_BAD_ARGS,
            "cannot decrypt secrets escrow bundle (wrong passphrase or corrupt file)",
            details={"detail": "decrypt failed"},
        ) from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _invalid_bundle("decrypted payload is not JSON") from exc
    entries = payload.get("secrets") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        raise _invalid_bundle("secrets list missing")
    out: list[tuple[str, bytes, int, int | None]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise _invalid_bundle("secret entry must be an object")
        key_name = entry.get("k")
        value_b64 = entry.get("v")
        if not isinstance(key_name, str) or not key_name or not isinstance(value_b64, str):
            raise _invalid_bundle("secret entry missing k/v")
        try:
            value = base64.b64decode(value_b64.encode("ascii"), validate=True)
            created_at = int(entry.get("created_at", 0))
            rotated_raw = entry.get("rotated_at")
            rotated_at = None if rotated_raw is None else int(rotated_raw)
        except (TypeError, ValueError, UnicodeDecodeError) as exc:
            raise _invalid_bundle("secret entry has invalid fields") from exc
        out.append((key_name, value, created_at, rotated_at))
    return out


def import_secrets_bundle(
    pool: DatabasePool,
    source: Path,
    passphrase: str,
    *,
    replace: bool = False,
) -> int:
    """Merge (or replace) a decrypted escrow bundle into the ``secrets`` table."""
    rows = _decrypt_bundle(source, passphrase)
    with pool.transaction() as conn:
        if replace:
            conn.execute("DELETE FROM secrets")
        for key_name, value, created_at, rotated_at in rows:
            conn.execute(
                """
                INSERT INTO secrets(k, v, created_at, rotated_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(k) DO UPDATE SET
                  v = excluded.v,
                  created_at = excluded.created_at,
                  rotated_at = excluded.rotated_at
                """,
                (key_name, value, created_at, rotated_at),
            )
    return len(rows)


def verify_decryptable_credentials(pool: DatabasePool) -> dict[str, int]:
    """Check that stored encrypted connector credentials decrypt with live keys."""
    repo = SecretRepo(pool)
    checked = 0
    failed = 0
    with pool.connect() as conn:
        rows = conn.execute(
            "SELECT credential_blob FROM connectors WHERE credential_blob IS NOT NULL"
        ).fetchall()
    for row in rows:
        blob = row["credential_blob"]
        if not blob:
            continue
        if isinstance(blob, str):
            blob = blob.encode("utf-8")
        checked += 1
        try:
            decrypt_credentials(repo, bytes(blob))
        except Exception:
            failed += 1
    try:
        with pool.connect() as conn:
            cli_rows = conn.execute("SELECT blob FROM connector_cli_state").fetchall()
    except Exception:
        cli_rows = []
    for row in cli_rows:
        blob = row["blob"]
        if not blob:
            continue
        checked += 1
        try:
            decrypt_credentials(repo, bytes(blob))
        except Exception:
            failed += 1
    return {
        "secrets": _secret_count(pool),
        "connector_credentials_checked": checked,
        "connector_credentials_failed": failed,
    }


def _secret_count(pool: DatabasePool) -> int:
    with pool.connect() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM secrets").fetchone()
    return int(row["n"] if row is not None else 0)


__all__ = [
    "DEFAULT_KDF_ITERATIONS",
    "SECRET_ESCROW_FORMAT",
    "SECRET_ESCROW_VERSION",
    "export_secrets_bundle",
    "import_secrets_bundle",
    "verify_decryptable_credentials",
]
