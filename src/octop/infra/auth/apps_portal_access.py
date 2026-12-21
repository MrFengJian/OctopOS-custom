"""Read-only route allowlist for passwordless apps-portal sessions (scope ``apps``).

Portal links are meant to open the MiniApp gallery and view MiniApps without
granting management or write access. Only the GET endpoints required to list,
render, and read a MiniApp are allowed, plus the two read-only POST query
endpoints (which never mutate state); all mutations and admin APIs stay blocked.
"""

from __future__ import annotations

import re

from octop.infra.auth.oauth_access import normalize_request_path

_APP_ID = r"app_[0-9A-Za-z]{6,32}"
_ALLOWED_GET_PATTERNS = (
    re.compile(r"^/api/apps$"),
    re.compile(rf"^/api/apps/{_APP_ID}$"),
    re.compile(rf"^/api/apps/{_APP_ID}/html$"),
    re.compile(rf"^/api/apps/{_APP_ID}/preview$"),
    re.compile(rf"^/api/apps/{_APP_ID}/tables$"),
    re.compile(rf"^/api/apps/{_APP_ID}/data-version$"),
    re.compile(rf"^/api/apps/{_APP_ID}/rows$"),
    re.compile(rf"^/api/apps/{_APP_ID}/aggregate$"),
    re.compile(rf"^/api/apps/{_APP_ID}/assets$"),
    re.compile(rf"^/api/apps/{_APP_ID}/assets/[^/]+$"),
    re.compile(rf"^/api/apps/{_APP_ID}/events$"),
    re.compile(rf"^/api/apps/{_APP_ID}/widget$"),
    re.compile(rf"^/api/apps/{_APP_ID}/services/[^/]+/media/[^/]+$"),
)
_ALLOWED_READ_POST_PATTERNS = (
    re.compile(rf"^/api/apps/{_APP_ID}/rows/query$"),
    re.compile(rf"^/api/apps/{_APP_ID}/aggregate/query$"),
)


def apps_portal_request_allowed(*, method: str | None, path: str | None) -> bool:
    """Whether a portal session may call this ``/api/apps`` route."""
    if method is None:
        return False
    normalized = normalize_request_path(path)
    if normalized is None:
        return False
    verb = method.upper()
    if verb == "GET":
        return any(pattern.fullmatch(normalized) for pattern in _ALLOWED_GET_PATTERNS)
    if verb == "POST":
        return any(pattern.fullmatch(normalized) for pattern in _ALLOWED_READ_POST_PATTERNS)
    return False
