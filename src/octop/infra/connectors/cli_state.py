"""Shared encrypted connector CLI login state with node-local materialized cache.

Each connector CLI keeps its isolated state under
``OCTOP_HOME/connector-cli/<kind>/<cli_config_key>/``. The directory remains a
node-local cache; its login-bearing files are snapshotted, encrypted with the
connector Fernet key, and stored in ``connector_cli_state`` so any replica can
materialize the same state after a failover. Revisions use compare-and-swap;
the database copy wins when two replicas diverge.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import json
import logging
import os
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from octop.infra.connectors.cli_keys import CLI_KINDS, resolve_cli_config_key
from octop.infra.connectors.crypto import decrypt_credentials, encrypt_credentials
from octop.infra.db.repos.connector_cli_state import ConnectorCliStateRepo, ConnectorCliStateRow
from octop.infra.db.repos.secrets import SecretRepo
from octop.infra.instance import get_instance_id
from octop.infra.utils.paths import PathLayout

logger = logging.getLogger(__name__)

STATE_MARKER_NAME = ".octop_cli_state.json"
STATE_VERSION = 1
MAX_STATE_FILE_BYTES = 4 * 1024 * 1024
MAX_STATE_TOTAL_BYTES = 16 * 1024 * 1024
MAX_STATE_FILES = 512

_IGNORED_DIR_NAMES = frozenset(
    {
        "attachments",
        "confirmations",
        "locks",
        "logs",
        "cache",
        "tmp",
        "node_modules",
        "__pycache__",
    }
)
_IGNORED_FILE_NAMES = frozenset({STATE_MARKER_NAME, ".DS_Store", "Thumbs.db"})
_IGNORED_FILE_SUFFIXES = (".tmp", ".lock", ".log", ".partial")


class CliStateError(ValueError):
    """Invalid or oversized connector CLI state snapshot."""


_DIR_LOCKS_GUARD = threading.Lock()
_DIR_LOCKS: dict[str, threading.RLock] = {}


def _dir_lock(config_dir: Path) -> threading.RLock:
    key = str(config_dir.resolve())
    with _DIR_LOCKS_GUARD:
        return _DIR_LOCKS.setdefault(key, threading.RLock())


@dataclass(frozen=True)
class CliStateSnapshot:
    files: tuple[tuple[str, bytes], ...]
    digest: str
    size_bytes: int

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(path for path, _raw in self.files)


@dataclass(frozen=True)
class _Marker:
    revision: int
    digest: str


def _is_ignored_dir_name(name: str) -> bool:
    return name in _IGNORED_DIR_NAMES


def _is_ignored_file_name(name: str) -> bool:
    return name in _IGNORED_FILE_NAMES or name.endswith(_IGNORED_FILE_SUFFIXES)


def _digest_files(files: list[dict[str, str]]) -> str:
    canonical = json.dumps(files, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(canonical).hexdigest()


def _snapshot_from_entries(entries: list[tuple[str, bytes]]) -> CliStateSnapshot:
    ordered = sorted(entries, key=lambda item: item[0])
    payload_files = [
        {"path": path, "data": base64.b64encode(raw).decode("ascii")} for path, raw in ordered
    ]
    return CliStateSnapshot(
        files=tuple(ordered),
        digest=_digest_files(payload_files),
        size_bytes=sum(len(raw) for _path, raw in ordered),
    )


def snapshot_dir(config_dir: Path) -> CliStateSnapshot:
    """Snapshot managed CLI state files below *config_dir* (no transient files)."""
    root = Path(config_dir)
    if not root.is_dir():
        return _snapshot_from_entries([])
    entries: list[tuple[str, bytes]] = []
    total = 0
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        dirs[:] = sorted(
            name
            for name in dirs
            if not _is_ignored_dir_name(name) and not (current_path / name).is_symlink()
        )
        for name in sorted(files):
            if _is_ignored_file_name(name):
                continue
            path = current_path / name
            if path.is_symlink():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if not path.is_file():
                continue
            if stat.st_size > MAX_STATE_FILE_BYTES:
                raise CliStateError(f"CLI state file is too large: {name} ({stat.st_size} bytes)")
            if len(entries) >= MAX_STATE_FILES:
                raise CliStateError("CLI state contains too many files")
            total += stat.st_size
            if total > MAX_STATE_TOTAL_BYTES:
                raise CliStateError("CLI state exceeds the total size limit")
            try:
                raw = path.read_bytes()
            except OSError as exc:
                raise CliStateError(f"cannot read CLI state file {name}: {exc}") from exc
            rel = path.relative_to(root).as_posix()
            entries.append((rel, raw))
    return _snapshot_from_entries(entries)


def _safe_rel_path(raw: str) -> str:
    if not isinstance(raw, str) or not raw or "\x00" in raw or "\\" in raw:
        raise CliStateError("invalid CLI state path")
    pure = PurePosixPath(raw)
    if pure.is_absolute() or any(part in ("", ".", "..") for part in pure.parts):
        raise CliStateError("invalid CLI state path")
    if _is_ignored_file_name(pure.name) or any(
        _is_ignored_dir_name(part) for part in pure.parts[:-1]
    ):
        raise CliStateError("transient path in CLI state archive")
    return pure.as_posix()


def _snapshot_from_payload(payload: dict[str, Any], digest: str) -> CliStateSnapshot:
    if payload.get("version") != STATE_VERSION:
        raise CliStateError("unsupported CLI state archive version")
    raw_files = payload.get("files")
    if not isinstance(raw_files, list):
        raise CliStateError("invalid CLI state archive")
    entries: list[tuple[str, bytes]] = []
    total = 0
    for item in raw_files:
        if not isinstance(item, dict):
            raise CliStateError("invalid CLI state archive entry")
        path = _safe_rel_path(str(item.get("path") or ""))
        encoded = item.get("data")
        if not isinstance(encoded, str):
            raise CliStateError("invalid CLI state archive data")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise CliStateError("invalid CLI state archive encoding") from exc
        if len(raw) > MAX_STATE_FILE_BYTES:
            raise CliStateError("CLI state file is too large")
        total += len(raw)
        if len(entries) >= MAX_STATE_FILES or total > MAX_STATE_TOTAL_BYTES:
            raise CliStateError("CLI state exceeds size limits")
        entries.append((path, raw))
    snap = _snapshot_from_entries(entries)
    if snap.digest != digest:
        raise CliStateError("CLI state checksum mismatch")
    return snap


def _read_marker(config_dir: Path, kind: str, state_key: str) -> _Marker | None:
    path = config_dir / STATE_MARKER_NAME
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    if raw.get("version") != STATE_VERSION:
        return None
    if raw.get("kind") != kind or raw.get("state_key") != state_key:
        return None
    revision = raw.get("revision")
    digest = raw.get("digest")
    if not isinstance(revision, int) or revision < 0 or not isinstance(digest, str):
        return None
    return _Marker(revision=revision, digest=digest)


def _write_marker(
    config_dir: Path,
    kind: str,
    state_key: str,
    *,
    revision: int,
    digest: str,
    paths: tuple[str, ...] | list[str],
) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": STATE_VERSION,
        "kind": kind,
        "state_key": state_key,
        "revision": int(revision),
        "digest": digest,
        "files": sorted(paths),
    }
    tmp = config_dir / f"{STATE_MARKER_NAME}.{uuid.uuid4().hex[:8]}.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    with contextlib.suppress(OSError):
        tmp.chmod(0o600)
    os.replace(tmp, config_dir / STATE_MARKER_NAME)


def _cleanup_managed_files(config_dir: Path, keep: set[str]) -> None:
    for current, dirs, files in os.walk(config_dir, topdown=True, followlinks=False):
        current_path = Path(current)
        dirs[:] = sorted(
            name
            for name in dirs
            if not _is_ignored_dir_name(name) and not (current_path / name).is_symlink()
        )
        for name in files:
            path = current_path / name
            rel = path.relative_to(config_dir).as_posix()
            if rel in keep or _is_ignored_file_name(name):
                continue
            try:
                if path.is_symlink() or path.is_file():
                    path.unlink()
            except OSError:
                continue
    for current, _dirs, _files in os.walk(config_dir, topdown=False, followlinks=False):
        current_path = Path(current)
        if current_path == config_dir or current_path.is_symlink():
            continue
        if current_path.name in _IGNORED_DIR_NAMES:
            continue
        try:
            current_path.rmdir()
        except OSError:
            continue


def _apply_snapshot(
    config_dir: Path,
    kind: str,
    state_key: str,
    snapshot: CliStateSnapshot,
    *,
    revision: int,
) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    # Drop the old marker first: an interrupted apply must be retried from the
    # DB, never mistaken for local dirty state and uploaded back.
    with contextlib.suppress(OSError):
        (config_dir / STATE_MARKER_NAME).unlink()
    targets = dict(snapshot.files)
    _cleanup_managed_files(config_dir, set(targets))
    root = config_dir.resolve()
    for rel, raw in snapshot.files:
        dest = config_dir / rel
        try:
            resolved = dest.parent.resolve()
        except OSError as exc:
            raise CliStateError(f"cannot resolve CLI state path: {exc}") from exc
        if not resolved.is_relative_to(root):
            raise CliStateError("CLI state path escapes the instance directory")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f"{dest.name}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_bytes(raw)
        with contextlib.suppress(OSError):
            tmp.chmod(0o600)
        os.replace(tmp, dest)
        with contextlib.suppress(OSError):
            dest.chmod(0o600)
    _write_marker(
        config_dir,
        kind,
        state_key,
        revision=revision,
        digest=snapshot.digest,
        paths=snapshot.paths,
    )


def _archive_payload(snapshot: CliStateSnapshot) -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "files": [
            {"path": path, "data": base64.b64encode(raw).decode("ascii")}
            for path, raw in snapshot.files
        ],
    }


def _check_state_owner(row: ConnectorCliStateRow | None, owner_user_id: int | None) -> None:
    if (
        row is not None
        and row.owner_user_id is not None
        and owner_user_id is not None
        and row.owner_user_id != owner_user_id
    ):
        raise CliStateError("CLI state belongs to another owner")


class CliStateStore:
    """Read/write encrypted CLI state snapshots and their local materializations."""

    def __init__(self, *, repo: ConnectorCliStateRepo, secret_repo: SecretRepo) -> None:
        self._repo = repo
        self._secret_repo = secret_repo

    def materialize(
        self,
        kind: str,
        state_key: str,
        config_dir: Path,
        *,
        owner_user_id: int | None = None,
    ) -> bool:
        if kind not in CLI_KINDS or not state_key:
            return False
        config_dir = Path(config_dir)
        with _dir_lock(config_dir):
            return self._materialize_locked(
                kind,
                state_key,
                config_dir,
                owner_user_id=owner_user_id,
            )

    def _materialize_locked(
        self,
        kind: str,
        state_key: str,
        config_dir: Path,
        *,
        owner_user_id: int | None,
    ) -> bool:
        row = self._repo.get(kind, state_key)
        _check_state_owner(row, owner_user_id)
        marker = _read_marker(config_dir, kind, state_key)
        local = snapshot_dir(config_dir)

        if row is None:
            if not local.files:
                return False
            if self._insert(kind, state_key, local, config_dir, owner_user_id):
                return True
            row = self._repo.get(kind, state_key)
            if row is None:
                return False
            _check_state_owner(row, owner_user_id)

        if marker is None:
            if local.digest == row.digest:
                _write_marker(
                    config_dir,
                    kind,
                    state_key,
                    revision=row.revision,
                    digest=row.digest,
                    paths=local.paths,
                )
                return False
            self._apply_row(config_dir, kind, state_key, row)
            return True

        if marker.revision == row.revision:
            if local.digest == marker.digest:
                if row.digest == marker.digest:
                    return False
                self._apply_row(config_dir, kind, state_key, row)
                return True
            if self._update(kind, state_key, local, config_dir, row.revision, owner_user_id):
                return True
            latest = self._repo.get(kind, state_key)
            if latest is not None:
                self._apply_row(config_dir, kind, state_key, latest)
                return True
            return False

        if marker.revision < row.revision:
            self._apply_row(config_dir, kind, state_key, row)
            return True

        # local marker is ahead of the DB row (e.g. restored older control-plane DB).
        if local.digest == marker.digest:
            if row.digest == local.digest:
                _write_marker(
                    config_dir,
                    kind,
                    state_key,
                    revision=row.revision,
                    digest=row.digest,
                    paths=local.paths,
                )
                return False
            if self._update(kind, state_key, local, config_dir, row.revision, owner_user_id):
                return True
        elif self._update(kind, state_key, local, config_dir, row.revision, owner_user_id):
            return True
        latest = self._repo.get(kind, state_key)
        if latest is not None:
            self._apply_row(config_dir, kind, state_key, latest)
            return True
        return False

    def commit(
        self,
        kind: str,
        state_key: str,
        config_dir: Path,
        *,
        owner_user_id: int | None = None,
    ) -> bool:
        if kind not in CLI_KINDS or not state_key:
            return False
        config_dir = Path(config_dir)
        with _dir_lock(config_dir):
            return self._commit_locked(
                kind,
                state_key,
                config_dir,
                owner_user_id=owner_user_id,
            )

    def _commit_locked(
        self,
        kind: str,
        state_key: str,
        config_dir: Path,
        *,
        owner_user_id: int | None,
    ) -> bool:
        row = self._repo.get(kind, state_key)
        _check_state_owner(row, owner_user_id)
        marker = _read_marker(config_dir, kind, state_key)
        local = snapshot_dir(config_dir)

        if marker is not None and local.digest == marker.digest:
            if row is not None and row.revision == marker.revision and row.digest != marker.digest:
                self._apply_row(config_dir, kind, state_key, row)
                return True
            return False

        if marker is None:
            if row is None:
                if not local.files:
                    return False
                return self._insert(kind, state_key, local, config_dir, owner_user_id)
            if local.digest == row.digest:
                _write_marker(
                    config_dir,
                    kind,
                    state_key,
                    revision=row.revision,
                    digest=row.digest,
                    paths=local.paths,
                )
                return False
            self._apply_row(config_dir, kind, state_key, row)
            return True

        if row is None:
            if not local.files:
                return False
            return self._insert(kind, state_key, local, config_dir, owner_user_id)

        if local.digest == row.digest:
            _write_marker(
                config_dir,
                kind,
                state_key,
                revision=row.revision,
                digest=row.digest,
                paths=local.paths,
            )
            return False

        if marker.revision == row.revision:
            if self._update(kind, state_key, local, config_dir, row.revision, owner_user_id):
                return True
            latest = self._repo.get(kind, state_key)
            if latest is not None:
                self._apply_row(config_dir, kind, state_key, latest)
                return True
            return False

        if marker.revision < row.revision:
            self._apply_row(config_dir, kind, state_key, row)
            return False

        if self._update(kind, state_key, local, config_dir, row.revision, owner_user_id):
            return True
        latest = self._repo.get(kind, state_key)
        if latest is not None:
            self._apply_row(config_dir, kind, state_key, latest)
            return True
        return False

    def delete(self, kind: str, state_key: str) -> bool:
        if kind not in CLI_KINDS or not state_key:
            return False
        return self._repo.delete(kind, state_key)

    def _encrypt(self, snapshot: CliStateSnapshot) -> bytes:
        return encrypt_credentials(self._secret_repo, _archive_payload(snapshot))

    def _insert(
        self,
        kind: str,
        state_key: str,
        snapshot: CliStateSnapshot,
        config_dir: Path,
        owner_user_id: int | None,
    ) -> bool:
        inserted = self._repo.insert(
            kind=kind,
            state_key=state_key,
            blob=self._encrypt(snapshot),
            digest=snapshot.digest,
            size_bytes=snapshot.size_bytes,
            owner_user_id=owner_user_id,
            updated_by_instance=get_instance_id(),
        )
        if inserted:
            _write_marker(
                config_dir,
                kind,
                state_key,
                revision=1,
                digest=snapshot.digest,
                paths=snapshot.paths,
            )
        return inserted

    def _update(
        self,
        kind: str,
        state_key: str,
        snapshot: CliStateSnapshot,
        config_dir: Path,
        expected_revision: int,
        owner_user_id: int | None,
    ) -> bool:
        updated = self._repo.update(
            kind=kind,
            state_key=state_key,
            blob=self._encrypt(snapshot),
            digest=snapshot.digest,
            size_bytes=snapshot.size_bytes,
            expected_revision=expected_revision,
            owner_user_id=owner_user_id,
            updated_by_instance=get_instance_id(),
        )
        if updated:
            _write_marker(
                config_dir,
                kind,
                state_key,
                revision=expected_revision + 1,
                digest=snapshot.digest,
                paths=snapshot.paths,
            )
        return updated

    def _apply_row(
        self,
        config_dir: Path,
        kind: str,
        state_key: str,
        row: ConnectorCliStateRow,
    ) -> None:
        payload = decrypt_credentials(self._secret_repo, row.blob)
        snapshot = _snapshot_from_payload(payload, row.digest)
        _apply_snapshot(config_dir, kind, state_key, snapshot, revision=row.revision)


class CliStateBinding:
    """Per-credential sync handle attached to decrypted connector credentials."""

    def __init__(
        self,
        *,
        store: CliStateStore,
        kind: str,
        state_key: str,
        owner_user_id: int | None = None,
    ) -> None:
        self._store = store
        self.kind = kind
        self.state_key = state_key
        self.owner_user_id = owner_user_id

    def config_dir(self) -> Path:
        return PathLayout.from_env().connector_cli_instance_dir(self.kind, self.state_key)

    def materialize(self, config_dir: Path | None = None) -> None:
        try:
            self._store.materialize(
                self.kind,
                self.state_key,
                config_dir or self.config_dir(),
                owner_user_id=self.owner_user_id,
            )
        except Exception:
            logger.warning(
                "connector CLI state materialize failed (kind=%s)", self.kind, exc_info=True
            )

    def commit(self, config_dir: Path | None = None) -> None:
        try:
            self._store.commit(
                self.kind,
                self.state_key,
                config_dir or self.config_dir(),
                owner_user_id=self.owner_user_id,
            )
        except Exception:
            logger.warning("connector CLI state sync failed (kind=%s)", self.kind, exc_info=True)


def make_cli_state_store(
    *,
    db: Any | None,
    secret_repo: SecretRepo,
) -> CliStateStore | None:
    if db is None:
        return None
    return CliStateStore(repo=ConnectorCliStateRepo(db), secret_repo=secret_repo)


def binding_for_creds(creds: Any) -> CliStateBinding | None:
    if not isinstance(creds, dict):
        return None
    binding = creds.get("_cli_state")
    return binding if isinstance(binding, CliStateBinding) else None


def attach_cli_state(
    creds: dict[str, Any],
    *,
    kind: str,
    store: CliStateStore | None,
    instance_id: str | None = None,
    owner_user_id: int | None = None,
    cli_config_key: str | None = None,
) -> CliStateBinding | None:
    """Attach a state-sync binding to *creds* without persisting it."""
    if store is None or kind not in CLI_KINDS or not isinstance(creds, dict):
        return None
    key = str(cli_config_key or "").strip()
    if not key:
        try:
            key = resolve_cli_config_key({**creds, "instance_id": instance_id})
        except ValueError:
            return None
    binding = CliStateBinding(
        store=store,
        kind=kind,
        state_key=key,
        owner_user_id=owner_user_id,
    )
    creds["_cli_state"] = binding
    return binding


def materialize_cli_state(creds: Any, config_dir: Path | None = None) -> None:
    binding = binding_for_creds(creds)
    if binding is not None:
        binding.materialize(config_dir)


def commit_cli_state(creds: Any, config_dir: Path | None = None) -> None:
    binding = binding_for_creds(creds)
    if binding is not None:
        binding.commit(config_dir)


__all__ = [
    "CliStateBinding",
    "CliStateError",
    "CliStateSnapshot",
    "CliStateStore",
    "STATE_MARKER_NAME",
    "attach_cli_state",
    "binding_for_creds",
    "commit_cli_state",
    "make_cli_state_store",
    "materialize_cli_state",
    "snapshot_dir",
]
