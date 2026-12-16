"""Compatibility re-export: client address resolution lives in infra."""

from octop.infra.utils.client_ip import (
    TRUSTED_PROXIES_ENV,
    UNKNOWN_CLIENT,
    resolve_client_ip,
)

__all__ = ["TRUSTED_PROXIES_ENV", "UNKNOWN_CLIENT", "resolve_client_ip"]
