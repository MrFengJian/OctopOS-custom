"""Multi-replica HA profile guards, workspace validation and readiness checks."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from octop.infra.errors import ErrorCode, OctopError
from octop.infra.utils.client_ip import TRUSTED_PROXIES_ENV

logger = logging.getLogger(__name__)

HA_ENV = "OCTOP_HA"
STRICT_WORKSPACE_ENV = "OCTOP_HA_STRICT_WORKSPACE"
WORKSPACE_PROBE_TIMEOUT_SECONDS = 2.0
WORKSPACE_PROBE_CACHE_SECONDS = 30.0
PRESENCE_TTL_SECONDS = 60

_TRUTHY = frozenset({"1", "true", "yes", "on"})

_MIGRATABLE_WORKSPACE_TYPES = frozenset(
    {
        "postgres",
        "s3",
        "cos",
        "oss",
        "obs",
        "tos",
        "opensandbox",
        "cubesandbox",
        "e2b_compat",
    }
)
_PROBEABLE_WORKSPACE_TYPES = frozenset({"postgres", "s3", "cos", "oss", "obs", "tos"})
_LOCAL_WORKSPACE_TYPES = frozenset({"local_shell", "filesystem", "docker"})


def ha_enabled() -> bool:
    """True when ``OCTOP_HA`` selects the multi-replica HA profile."""
    return os.environ.get(HA_ENV, "").strip().lower() in _TRUTHY


def ha_strict_workspace() -> bool:
    """True when non-migratable HA workspace backends are rejected."""
    return os.environ.get(STRICT_WORKSPACE_ENV, "").strip().lower() in _TRUTHY


def assert_ha_database_supported(database: Any) -> None:
    """Reject SQLite under HA: the HA profile requires the PostgreSQL control plane."""
    if ha_enabled() and not database.is_postgresql:
        raise OctopError(
            ErrorCode.INTERNAL_ERROR,
            "OCTOP_HA=1 requires the PostgreSQL control plane; SQLite is single-instance",
            details={"ha": True, "driver": getattr(database, "driver", "")},
        )


@dataclass(frozen=True)
class HAConfigIssue:
    code: str
    message: str


@dataclass(frozen=True)
class HAConfigReport:
    fatal: tuple[HAConfigIssue, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.fatal

    @property
    def reason(self) -> str:
        return self.fatal[0].code if self.fatal else ""

    @property
    def detail(self) -> str:
        return "; ".join(issue.message for issue in self.fatal)

    def details(self) -> dict[str, Any]:
        return {
            "ha": True,
            "issues": [{"code": issue.code, "message": issue.message} for issue in self.fatal],
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class WorkspaceBackendIssue:
    code: str
    detail: str


def _package_version() -> str:
    try:
        from octop import __version__  # noqa: PLC0415

        return str(__version__)
    except Exception:  # noqa: BLE001 - version is diagnostic only
        return ""


def _parse_agent_config(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _resolve_backend(backend: Any, storage_backend_repo: Any | None) -> Any:
    if backend is None:
        return None
    from octop.infra.backend.resolver import resolve_agent_backend_spec  # noqa: PLC0415

    return resolve_agent_backend_spec(backend, repo=storage_backend_repo)


def _inspect_backend_leaves(
    backend: Any,
    *,
    storage_backend_repo: Any | None = None,
) -> tuple[WorkspaceBackendIssue | None, tuple[dict[str, Any], ...]]:
    if backend is None:
        return (
            WorkspaceBackendIssue(
                "workspace_backend_not_migratable",
                "default local_shell workspace is node-local and is not shared across replicas",
            ),
            (),
        )
    try:
        resolved = _resolve_backend(backend, storage_backend_repo)
    except Exception as exc:  # noqa: BLE001 - surface config errors as validation issues
        return (
            WorkspaceBackendIssue(
                "workspace_backend_invalid",
                f"cannot resolve workspace backend: {exc}",
            ),
            (),
        )
    if resolved is None:
        return (
            WorkspaceBackendIssue(
                "workspace_backend_not_migratable",
                "default local_shell workspace is node-local and is not shared across replicas",
            ),
            (),
        )

    issues: list[str] = []
    invalid = False
    probes: list[dict[str, Any]] = []

    def walk(node: Any, path: str) -> None:
        nonlocal invalid
        if isinstance(node, str):
            node = {"type": node}
        if not isinstance(node, Mapping):
            invalid = True
            issues.append(f"{path}: invalid backend spec")
            return
        kind = str(node.get("type") or "").strip().lower()
        if not kind:
            invalid = True
            issues.append(f"{path}: backend spec is missing 'type'")
            return
        if kind == "named":
            invalid = True
            issues.append(f"{path}: unresolved named backend {node.get('name')!r}")
            return
        if kind == "composite":
            default = node.get("default")
            if default is None:
                invalid = True
                issues.append(f"{path}.default: composite backend is missing a default")
            else:
                walk(default, f"{path}.default")
            routes = node.get("routes")
            if routes is not None:
                if not isinstance(routes, Mapping):
                    invalid = True
                    issues.append(f"{path}.routes: must be a mapping")
                else:
                    for prefix, sub in routes.items():
                        walk(sub, f"{path}.routes[{prefix!r}]")
            return
        if kind in _MIGRATABLE_WORKSPACE_TYPES:
            if kind == "e2b_compat":
                lifecycle = str(node.get("lifecycle") or "ephemeral").strip().lower()
                if lifecycle != "persistent":
                    issues.append(
                        f"{path}: e2b_compat ephemeral sandbox is not migratable workspace storage"
                    )
                    return
            if kind in _PROBEABLE_WORKSPACE_TYPES:
                probes.append(dict(node))
            return
        if kind in _LOCAL_WORKSPACE_TYPES:
            root = str(node.get("root_dir") or "").strip()
            suffix = f" root_dir={root}" if root else ""
            issues.append(f"{path}: {kind}{suffix} is node-local and not migratable")
            return
        issues.append(f"{path}: backend type {kind!r} is not a migratable workspace storage")

    walk(resolved, "backend")
    if issues:
        code = "workspace_backend_invalid" if invalid else "workspace_backend_not_migratable"
        return WorkspaceBackendIssue(code, "; ".join(issues)), ()
    return None, tuple(probes)


def inspect_workspace_backend(
    backend: Any,
    *,
    storage_backend_repo: Any | None = None,
) -> WorkspaceBackendIssue | None:
    issue, _probes = _inspect_backend_leaves(
        backend,
        storage_backend_repo=storage_backend_repo,
    )
    return issue


_LOCAL_ONLY_CAPABILITIES: dict[str, str] = {
    "obsidian-cli": "requires the local Obsidian desktop app and vault on the host",
}


def assert_ha_capability_allowed(
    capability: str,
    detail: str,
    *,
    status: int = 409,
) -> None:
    """Reject an operation that is not supported safely in the HA profile."""
    if not ha_enabled():
        return
    raise OctopError(
        ErrorCode.HA_CAPABILITY_UNSUPPORTED,
        f"HA mode does not support {capability!r}: {detail}",
        status=status,
        details={"capability": capability, "detail": detail},
    )


def assert_ha_local_capability_allowed(capability: str) -> None:
    """Reject capabilities that cannot work across HA replicas with a clear error."""
    if not ha_enabled():
        return
    detail = _LOCAL_ONLY_CAPABILITIES.get(capability)
    if detail is None:
        return
    raise OctopError(
        ErrorCode.HA_CAPABILITY_UNSUPPORTED,
        f"HA mode does not support local-only capability {capability!r}: {detail}",
        details={"capability": capability, "detail": detail},
    )


def assert_agent_workspace_backend_allowed(
    backend: Any,
    *,
    storage_backend_repo: Any | None = None,
    label: str = "",
) -> None:
    """Validate an expert's workspace backend for create/update/start in HA mode."""
    if not ha_enabled():
        return
    issue, _probes = _inspect_backend_leaves(
        backend,
        storage_backend_repo=storage_backend_repo,
    )
    if issue is None:
        return
    prefix = f"{label}: " if label else ""
    if issue.code == "workspace_backend_invalid" or ha_strict_workspace():
        raise OctopError(
            ErrorCode.WORKSPACE_BACKEND_NOT_MIGRATABLE,
            f"HA mode requires a migratable workspace backend: {prefix}{issue.detail}",
            details={"detail": issue.detail, "code": issue.code, "label": label},
        )
    logger.warning("HA workspace backend is not migratable: %s%s", prefix, issue.detail)


def _normalize_proxy_token(raw: str) -> str:
    text = raw.strip()
    if not text:
        return ""
    if text.startswith("["):
        end = text.find("]")
        if end != -1:
            text = text[1:end]
    elif text.count(":") == 1:
        host, _, port = text.partition(":")
        if port.isdigit():
            text = host
    return text


def _check_trusted_proxies() -> tuple[list[HAConfigIssue], list[str]]:
    raw = os.environ.get(TRUSTED_PROXIES_ENV, "").strip()
    if not raw:
        return (
            [],
            [
                "OCTOP_TRUSTED_PROXIES is not set; HA mode trusts loopback proxies only. "
                "Set it to the Ingress/proxy CIDR(s) when traffic arrives through a reverse proxy."
            ],
        )
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    invalid: list[str] = []
    for entry in raw.split(","):
        token = _normalize_proxy_token(entry)
        if not token:
            continue
        try:
            networks.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            invalid.append(entry.strip())
    if invalid:
        return (
            [
                HAConfigIssue(
                    "invalid_trusted_proxies",
                    "OCTOP_TRUSTED_PROXIES has invalid IP/CIDR entries: " + ", ".join(invalid),
                )
            ],
            [],
        )
    if not networks:
        return (
            [
                HAConfigIssue(
                    "invalid_trusted_proxies",
                    "OCTOP_TRUSTED_PROXIES has no valid IP/CIDR entries",
                )
            ],
            [],
        )
    if all(network.is_loopback for network in networks):
        return (
            [],
            [
                "OCTOP_TRUSTED_PROXIES only trusts loopback addresses; requests routed through "
                "an Ingress or reverse proxy may appear to come from the proxy IP."
            ],
        )
    return [], []


def _service_repo(services: Any, name: str) -> Any | None:
    repo = getattr(services, name, None)
    if repo is not None:
        return repo
    repos = getattr(services, "repos", None)
    return getattr(repos, name, None) if repos is not None else None


def _default_probe_workspace_backend(spec: dict[str, Any]) -> Any:
    if str(spec.get("type") or "").strip().lower() == "tos":
        from octop.infra.backend.probe import _probe_tos  # noqa: PLC0415

        return _probe_tos(dict(spec))
    from octop_harness.backends.probe import probe_backend  # noqa: PLC0415

    return probe_backend(dict(spec))


class HAConfigChecker:
    """Validate HA runtime config and cache short workspace reachability probes."""

    def __init__(
        self,
        *,
        config: Any,
        services: Any,
        paths: Any | None = None,
        instance_id: str = "",
        version: str = "",
        probe_fn: Callable[[dict[str, Any]], Any] | None = None,
        probe_timeout: float = WORKSPACE_PROBE_TIMEOUT_SECONDS,
        probe_cache_seconds: float = WORKSPACE_PROBE_CACHE_SECONDS,
    ) -> None:
        self._config = config
        self._services = services
        self._paths = paths
        self._instance_id = str(instance_id or "")
        self._version = str(version or "") or _package_version()
        self._probe_fn = probe_fn or _default_probe_workspace_backend
        self._probe_timeout = max(0.05, float(probe_timeout))
        self._probe_cache_seconds = max(0.0, float(probe_cache_seconds))
        self._probe_lock = threading.Lock()
        self._probe_cache: dict[str, tuple[float, bool, str]] = {}

    def reset_probe_cache(self) -> None:
        with self._probe_lock:
            self._probe_cache.clear()

    def validate(
        self,
        *,
        probe: bool = False,
        strict: bool | None = None,
    ) -> HAConfigReport:
        if not ha_enabled():
            return HAConfigReport()
        strict_mode = ha_strict_workspace() if strict is None else bool(strict)
        fatal: list[HAConfigIssue] = []
        warnings: list[str] = []

        db = getattr(self._services, "db", None)
        dialect = getattr(db, "dialect", None)
        if dialect is not None:
            if dialect != "postgresql":
                fatal.append(
                    HAConfigIssue(
                        "ha_requires_postgresql",
                        "OCTOP_HA=1 requires the PostgreSQL control plane; SQLite is single-instance",
                    )
                )
        else:
            driver = str(getattr(getattr(self._config, "database", None), "driver", "") or "")
            if driver and driver != "postgresql":
                fatal.append(
                    HAConfigIssue(
                        "ha_requires_postgresql",
                        "OCTOP_HA=1 requires the PostgreSQL control plane",
                    )
                )

        proxy_fatal, proxy_warnings = _check_trusted_proxies()
        fatal.extend(proxy_fatal)
        warnings.extend(proxy_warnings)
        pg_fatal, pg_warnings = self._postgres_runtime_checks()
        fatal.extend(pg_fatal)
        warnings.extend(pg_warnings)

        workspace_fatal, workspace_warnings, targets = self._workspace_checks(strict_mode)
        fatal.extend(workspace_fatal)
        warnings.extend(workspace_warnings)
        warnings.extend(self._peer_config_warnings())
        warnings.extend(self._local_state_warnings())
        if probe and not fatal:
            fatal.extend(self._probe_targets(targets))

        return HAConfigReport(
            fatal=tuple(fatal),
            warnings=tuple(dict.fromkeys(warnings)),
        )

    def _postgres_runtime_checks(self) -> tuple[list[HAConfigIssue], list[str]]:
        database = getattr(self._config, "database", None)
        if database is None or not getattr(database, "is_postgresql", False):
            return [], []
        fatal: list[HAConfigIssue] = []
        warnings: list[str] = []
        mode = str(getattr(database, "pooling_mode", "session") or "session").strip().lower()
        direct = str(getattr(database, "direct_url", "") or "").strip()
        if mode not in {"session", "transaction"}:
            fatal.append(
                HAConfigIssue(
                    "ha_postgres_invalid_pooling_mode",
                    "database.pooling_mode must be session or transaction",
                )
            )
        elif mode == "transaction":
            if not direct:
                fatal.append(
                    HAConfigIssue(
                        "ha_postgres_transaction_pooling_requires_direct_url",
                        "PostgreSQL transaction pooling requires database.direct_url "
                        "(OCTOP_DATABASE_DIRECT_URL) for LISTEN, migrations and session "
                        "advisory locks",
                    )
                )
            else:
                primary = ""
                try:
                    primary = str(database.postgresql_conninfo())
                except Exception:
                    primary = ""
                if primary and direct == primary:
                    fatal.append(
                        HAConfigIssue(
                            "ha_postgres_transaction_pooling_direct_url_is_pooled",
                            "database.direct_url must point directly at PostgreSQL, not "
                            "at the PgBouncer/RDS Proxy transaction-pooling URL",
                        )
                    )
                else:
                    warnings.append(
                        "PostgreSQL transaction pooling mode is enabled; LISTEN, migrations "
                        "and session advisory locks use OCTOP_DATABASE_DIRECT_URL. Keep that "
                        "DSN pointed directly at PostgreSQL, bypassing PgBouncer/RDS Proxy."
                    )
        if str(getattr(database, "sslmode", "") or "").strip().lower() == "disable":
            warnings.append(
                "database.sslmode=disable turns off PostgreSQL TLS; use require, "
                "verify-ca or verify-full on shared networks"
            )
        return fatal, warnings

    def _workspace_checks(
        self,
        strict: bool,
    ) -> tuple[list[HAConfigIssue], list[str], dict[str, list[Any]]]:
        agent_repo = _service_repo(self._services, "agent_repo")
        if agent_repo is None:
            return [], [], {}
        storage_backend_repo = _service_repo(self._services, "storage_backend_repo")
        try:
            rows = list(agent_repo.list_all(include_disabled=False))
        except Exception as exc:  # noqa: BLE001 - readiness reports config errors
            return (
                [HAConfigIssue("workspace_backend_invalid", f"cannot list agents: {exc}")],
                [],
                {},
            )

        fatal: list[HAConfigIssue] = []
        warnings: list[str] = []
        targets: dict[str, list[Any]] = {}
        for row in rows:
            agent_id = str(getattr(row, "agent_id", "") or "")
            name = str(getattr(row, "name", "") or "")
            label = f"agent {agent_id} ({name})" if name else f"agent {agent_id}"
            cfg = _parse_agent_config(getattr(row, "config_json", None))
            issue, probes = _inspect_backend_leaves(
                cfg.get("backend"),
                storage_backend_repo=storage_backend_repo,
            )
            if issue is not None:
                message = f"{label}: {issue.detail}"
                if issue.code == "workspace_backend_invalid" or strict:
                    fatal.append(HAConfigIssue(issue.code, message))
                else:
                    warnings.append(message)
                continue
            for leaf in probes:
                key = json.dumps(leaf, sort_keys=True, default=str)
                if key in targets:
                    labels = targets[key][1]
                    if label not in labels:
                        labels.append(label)
                else:
                    targets[key] = [leaf, [label]]
        return fatal, warnings, targets

    def _local_state_warnings(self) -> list[str]:
        """Warn about enabled features whose state stays on one node."""
        warnings: list[str] = []
        channel_repo = _service_repo(self._services, "channel_repo")
        if channel_repo is not None:
            try:
                channels = list(channel_repo.list_all(include_disabled=False))
            except Exception:
                channels = []
            feishu_ids = [
                str(getattr(row, "channel_id", "") or "")
                for row in channels
                if str(getattr(row, "kind", "") or "").strip().lower() in {"feishu", "lark"}
            ]
            if feishu_ids:
                from octop.infra.gateway.inbound_dedup import (  # noqa: PLC0415
                    inbound_dedup_enabled,
                )

                if inbound_dedup_enabled():
                    warnings.append(
                        "enabled Feishu channel(s) "
                        + ", ".join(sorted(feishu_ids))
                        + " keep node-local feishu-dedup.sqlite as a local cache; "
                        "cross-replica duplicates are covered by the inbound dedup ledger"
                    )
                else:
                    warnings.append(
                        "enabled Feishu channel(s) "
                        + ", ".join(sorted(feishu_ids))
                        + " use node-local feishu-dedup.sqlite; failover may duplicate messages"
                    )
        paths = self._paths
        root = getattr(paths, "root", None) if paths is not None else None
        if isinstance(root, Path):
            env_path = root / "env"
            try:
                if env_path.is_file():
                    warnings.append(
                        "node-local env file "
                        + str(env_path)
                        + " is present; HA API writes are rejected, manage shared "
                        "environment through deployment/Helm env and remove per-replica files"
                    )
            except OSError:
                logger.debug("failed checking node-local env file", exc_info=True)
        connector_repo = _service_repo(self._services, "connector_repo")
        if connector_repo is not None:
            try:
                connectors = list(connector_repo.list_all())
            except Exception:
                connectors = []
            unsupported = sorted(
                {
                    str(getattr(row, "instance_id", "") or "")
                    for row in connectors
                    if str(getattr(row, "kind", "") or "") == "obsidian-cli"
                }
            )
            if unsupported:
                warnings.append(
                    "obsidian-cli connector(s) "
                    + ", ".join(unsupported)
                    + " are disabled in HA mode because they require a host-local Obsidian app/vault"
                )
        return warnings

    def _peer_config_warnings(self) -> list[str]:
        db = getattr(self._services, "db", None)
        if db is None:
            return []
        try:
            from octop.infra.db.repos.ha_state import HaStateRepo  # noqa: PLC0415

            rows = HaStateRepo(db).list_presence(ttl_seconds=PRESENCE_TTL_SECONDS)
        except Exception:  # noqa: BLE001 - peer metadata is diagnostic only
            return []
        local_version = self._version
        local_timezone = str(getattr(self._config, "default_timezone", "") or "")
        warnings: list[str] = []
        for row in rows:
            if self._instance_id and row.instance_id == self._instance_id:
                continue
            if row.version and local_version and row.version != local_version:
                warnings.append(
                    f"peer replica {row.instance_id} runs version {row.version}, "
                    f"this replica runs {local_version}"
                )
            if row.timezone and local_timezone and row.timezone != local_timezone:
                warnings.append(
                    f"peer replica {row.instance_id} uses timezone {row.timezone}, "
                    f"this replica uses {local_timezone}"
                )
        return warnings

    def _interpret_probe(self, result: Any) -> tuple[bool, str]:
        if isinstance(result, Mapping):
            ok = bool(result.get("ok"))
            message = (
                result.get("message")
                or result.get("message_key")
                or result.get("error")
                or ("" if ok else "probe failed")
            )
            return ok, str(message)
        if isinstance(result, tuple) and len(result) == 2:
            return bool(result[0]), str(result[1] or "")
        if isinstance(result, bool):
            return result, "" if result else "probe returned false"
        if isinstance(result, str):
            return not result, result
        if result is None:
            return True, ""
        return bool(result), "" if result else "probe failed"

    def _probe_once(self, spec: dict[str, Any]) -> tuple[bool, str]:
        outcome: dict[str, Any] = {"done": False, "ok": False, "error": "probe did not complete"}

        def run() -> None:
            try:
                ok, error = self._interpret_probe(self._probe_fn(dict(spec)))
                outcome.update(done=True, ok=ok, error=error)
            except Exception as exc:  # noqa: BLE001 - report probe failure via readiness
                outcome.update(done=True, ok=False, error=f"{type(exc).__name__}: {exc}")

        thread = threading.Thread(target=run, daemon=True, name="ha-workspace-probe")
        thread.start()
        thread.join(self._probe_timeout)
        if not outcome["done"]:
            return False, f"probe timed out after {self._probe_timeout:g}s"
        return bool(outcome["ok"]), str(outcome["error"])

    def _probe_targets(self, targets: Mapping[str, list[Any]]) -> list[HAConfigIssue]:
        if not targets:
            return []
        issues: list[HAConfigIssue] = []
        for key, value in targets.items():
            spec, labels = value[0], list(value[1])
            fresh_probe = False
            with self._probe_lock:
                now = time.monotonic()
                cached = self._probe_cache.get(key)
                if cached is None or now - cached[0] > self._probe_cache_seconds:
                    ok, error = self._probe_once(spec)
                    self._probe_cache[key] = (now, ok, error)
                    fresh_probe = True
                else:
                    _at, ok, error = cached
            if fresh_probe and not ok:
                from octop.infra.metrics import METRICS  # noqa: PLC0415

                METRICS.inc("workspace_probe_failures_total")
            if not ok:
                kind = str(spec.get("type") or "?")
                issues.append(
                    HAConfigIssue(
                        "workspace_backend_unreachable",
                        f"workspace backend {kind} for {', '.join(labels)} "
                        f"is unreachable: {error or 'probe failed'}",
                    )
                )
        return issues


def validate_ha_startup(checker: HAConfigChecker) -> HAConfigReport:
    """Run the non-probing HA config check used during server startup."""
    report = checker.validate(probe=False)
    for warning in report.warnings:
        logger.warning("HA configuration warning: %s", warning)
    if report.fatal:
        raise OctopError(
            ErrorCode.INTERNAL_ERROR,
            f"HA configuration is invalid: {report.detail}",
            details=report.details(),
        )
    return report


__all__ = [
    "HAConfigChecker",
    "HAConfigIssue",
    "HAConfigReport",
    "HA_ENV",
    "PRESENCE_TTL_SECONDS",
    "STRICT_WORKSPACE_ENV",
    "WORKSPACE_PROBE_CACHE_SECONDS",
    "WORKSPACE_PROBE_TIMEOUT_SECONDS",
    "WorkspaceBackendIssue",
    "assert_agent_workspace_backend_allowed",
    "assert_ha_capability_allowed",
    "assert_ha_database_supported",
    "assert_ha_local_capability_allowed",
    "ha_enabled",
    "ha_strict_workspace",
    "inspect_workspace_backend",
    "validate_ha_startup",
]
