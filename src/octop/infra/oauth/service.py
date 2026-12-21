"""OAuth 2.1 authorization server core for external MCP connectors.

Implements the flow WorkBuddy connectors expect (dynamic registration + PKCE
authorization code + rotating refresh tokens). The access token is a
``purpose="oauth"`` JWT minted by :mod:`octop.infra.auth.tokens`; refresh
tokens are opaque and stored hashed in ``oauth_refresh_tokens``.
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from octop.infra.auth.tokens import PURPOSE_OAUTH, InvalidToken, decode_token, sign_token
from octop.infra.db.repos.oauth import OAuthClientRow, OAuthRefreshRow
from octop.infra.utils.ulid import new_ulid

SUPPORTED_SCOPES = ("miniapp.read", "miniapp.write")
DEFAULT_SCOPE = " ".join(SUPPORTED_SCOPES)
MCP_RESOURCE_PATH = "/api/mcp/miniapps"

AUTH_CODE_TTL_SECONDS = 300
ACCESS_TOKEN_TTL_SECONDS = 3600
REFRESH_TOKEN_TTL_SECONDS = 60 * 24 * 3600

# WorkBuddy / CodeBuddy dynamic-registration whitelist (open platform connector
# docs, "OAuth 授权" section). Hosts match at any subdomain depth.
ALLOWED_CLIENT_NAMES = frozenset({"WorkBuddy Connector", "CodeBuddy"})
# A client_name must be built only from these product words, so an unrelated
# app cannot register itself as a WorkBuddy connector.
_ALLOWED_CLIENT_NAME_RE = re.compile(
    r"^(?:workbuddy|codebuddy)(?:[\s/_-]+(?:workbuddy|codebuddy|connector|mcp|"
    r"client|desktop|ide|cli|app|personal|ai|plugin))*$",
    re.IGNORECASE,
)
ALLOWED_REDIRECT_HOSTS = (
    "workbuddy.cn",
    "codebuddy.cn",
    "workbuddy.ai",
    "copilot.tencent.com",
    "staging-codebuddy.tencent.com",
)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
TOKEN_ENDPOINT_AUTH_METHODS = ("none", "client_secret_post", "client_secret_basic")
_SUPPORTED_GRANTS = frozenset({"authorization_code", "refresh_token"})
_PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
_PKCE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9\-_]{43,128}$")


class OAuthError(Exception):
    """An RFC 6749 style OAuth error."""

    def __init__(self, error: str, description: str = "", status_code: int = 400) -> None:
        super().__init__(description or error)
        self.error = error
        self.description = description
        self.status_code = status_code


@dataclass(frozen=True)
class AuthorizeRequest:
    client: OAuthClientRow
    redirect_uri: str
    scope: str
    state: str
    code_challenge: str
    resource: str


def token_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def pkce_challenge(verifier: str) -> str:
    if not _PKCE_VERIFIER_RE.fullmatch(verifier):
        raise ValueError("code_verifier must be 43-128 unreserved characters")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _client_name_allowed(name: str) -> bool:
    if name in ALLOWED_CLIENT_NAMES:
        return True
    normalized = " ".join(name.split())
    if not normalized or len(normalized) > 120:
        return False
    return bool(_ALLOWED_CLIENT_NAME_RE.fullmatch(normalized))


def _is_loopback_host(host: str) -> bool:
    return (host or "").lower().rstrip(".") in LOOPBACK_HOSTS


def _redirect_host_allowed(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    if host in LOOPBACK_HOSTS:
        return True
    return any(host == suffix or host.endswith("." + suffix) for suffix in ALLOWED_REDIRECT_HOSTS)


def validate_redirect_uri(uri: str) -> None:
    parsed = urlparse(uri)
    host = (parsed.hostname or "").lower()
    if not host or not parsed.netloc or "@" in parsed.netloc:
        raise OAuthError("invalid_redirect_uri", "redirect_uri must be an absolute URL")
    if parsed.fragment:
        raise OAuthError("invalid_redirect_uri", "redirect_uri must not contain a fragment")
    scheme = (parsed.scheme or "").lower()
    if _is_loopback_host(host):
        # RFC 8252 §7.3: native apps use http loopback redirects on any port.
        if scheme not in ("http", "https"):
            raise OAuthError("invalid_redirect_uri", "redirect_uri must use http or https")
        return
    if scheme != "https":
        raise OAuthError("invalid_redirect_uri", "redirect_uri must use https")
    if not _redirect_host_allowed(host):
        raise OAuthError("invalid_redirect_uri", "redirect_uri host is not allowed")


def _redirect_uri_matches(registered: str, requested: str) -> bool:
    if registered == requested:
        return True
    reg = urlparse(registered)
    req = urlparse(requested)
    if not _is_loopback_host(reg.hostname or ""):
        return False
    if not req.netloc or "@" in req.netloc:
        return False
    # RFC 8252 §7.3: loopback redirects may vary the port from registration.
    return (
        (reg.scheme or "").lower() == (req.scheme or "").lower()
        and (req.hostname or "").lower() == (reg.hostname or "").lower()
        and reg.path == req.path
        and reg.query == req.query
        and not req.fragment
    )


def parse_scope(raw: Any, *, default: str = DEFAULT_SCOPE) -> list[str]:
    text = str(raw).strip() if raw is not None else ""
    if not text:
        text = default
    scopes: list[str] = []
    for item in text.split():
        if item not in SUPPORTED_SCOPES:
            raise OAuthError("invalid_scope", f"unsupported scope: {item}")
        if item not in scopes:
            scopes.append(item)
    if not scopes:
        raise OAuthError("invalid_scope", "at least one scope is required")
    return scopes


class OAuthService:
    def __init__(self, *, repos: Any, config: Any) -> None:
        self._repos = repos
        self._config = config

    @property
    def _repo(self) -> Any:
        return self._repos.oauth_repo

    # ----- metadata -------------------------------------------------------

    def issuer(self, origin: str) -> str:
        base = str(getattr(self._config, "public_base_url", "") or "").strip().rstrip("/")
        return base or origin.rstrip("/")

    def resource_url(self, issuer: str) -> str:
        return f"{issuer}{MCP_RESOURCE_PATH}"

    def protected_resource_metadata(self, issuer: str) -> dict[str, Any]:
        return {
            "resource": self.resource_url(issuer),
            "authorization_servers": [issuer],
            "scopes_supported": list(SUPPORTED_SCOPES),
            "bearer_methods_supported": ["header"],
        }

    def authorization_server_metadata(self, issuer: str) -> dict[str, Any]:
        return {
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/oauth/authorize",
            "token_endpoint": f"{issuer}/oauth/token",
            "registration_endpoint": f"{issuer}/oauth/register",
            "revocation_endpoint": f"{issuer}/oauth/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": list(TOKEN_ENDPOINT_AUTH_METHODS),
            "scopes_supported": list(SUPPORTED_SCOPES),
            "authorization_response_iss_parameter_supported": True,
        }

    # ----- dynamic client registration (RFC 7591) ------------------------

    def register_client(self, metadata: Any, *, created_ip: str = "") -> dict[str, Any]:
        if not isinstance(metadata, dict):
            raise OAuthError("invalid_client_metadata", "body must be a JSON object")
        client_name = str(metadata.get("client_name") or "").strip()
        if not client_name or not _client_name_allowed(client_name):
            raise OAuthError("invalid_client_metadata", "client_name is not allowed")
        raw_redirects = metadata.get("redirect_uris")
        if (
            not isinstance(raw_redirects, list)
            or not raw_redirects
            or not all(isinstance(uri, str) and uri.strip() for uri in raw_redirects)
        ):
            raise OAuthError(
                "invalid_redirect_uri", "redirect_uris must be a non-empty list of URLs"
            )
        redirect_uris = [uri.strip() for uri in raw_redirects]
        for uri in redirect_uris:
            validate_redirect_uri(uri)
        grant_types = metadata.get("grant_types") or ["authorization_code", "refresh_token"]
        if (
            not isinstance(grant_types, list)
            or not all(isinstance(g, str) for g in grant_types)
            or not set(grant_types) <= _SUPPORTED_GRANTS
            or "authorization_code" not in grant_types
        ):
            raise OAuthError("invalid_client_metadata", "unsupported grant_types")
        response_types = metadata.get("response_types") or ["code"]
        if not isinstance(response_types, list) or any(r != "code" for r in response_types):
            raise OAuthError("invalid_client_metadata", "only response_type=code is supported")
        auth_method = str(metadata.get("token_endpoint_auth_method") or "none")
        if auth_method not in TOKEN_ENDPOINT_AUTH_METHODS:
            raise OAuthError("invalid_client_metadata", "unsupported token_endpoint_auth_method")
        scope = " ".join(parse_scope(metadata.get("scope")))
        client_id = "oac_" + secrets.token_urlsafe(18)
        client_secret: str | None = None
        secret_hash: str | None = None
        if auth_method != "none":
            client_secret = "ocs_" + secrets.token_urlsafe(24)
            secret_hash = token_hash(client_secret)
        self._repo.create_client(
            client_id=client_id,
            client_name=client_name,
            client_secret_hash=secret_hash,
            redirect_uris=redirect_uris,
            grant_types=list(grant_types),
            response_types=list(response_types),
            token_endpoint_auth_method=auth_method,
            scope=scope,
            created_ip=created_ip,
        )
        result: dict[str, Any] = {
            "client_id": client_id,
            "client_id_issued_at": int(time.time()),
            "client_name": client_name,
            "redirect_uris": redirect_uris,
            "grant_types": list(grant_types),
            "response_types": list(response_types),
            "token_endpoint_auth_method": auth_method,
            "scope": scope,
        }
        if client_secret is not None:
            result["client_secret"] = client_secret
            result["client_secret_expires_at"] = 0
        return result

    # ----- client authentication -----------------------------------------

    def authenticate_client(
        self,
        client_id: str,
        client_secret: str | None,
        *,
        auth_method: str | None = None,
    ) -> OAuthClientRow:
        client: OAuthClientRow | None = self._repo.get_client(client_id) if client_id else None
        if client is None or client.disabled_at is not None:
            raise OAuthError("invalid_client", "unknown client", 401)
        expected = client.token_endpoint_auth_method
        if auth_method is not None:
            if expected == "none":
                if client_secret:
                    raise OAuthError("invalid_client", "public client must not send a secret", 401)
            elif auth_method != expected:
                raise OAuthError(
                    "invalid_client",
                    "client authentication method does not match registration",
                    401,
                )
        if expected != "none":
            if not client_secret or not client.client_secret_hash:
                raise OAuthError("invalid_client", "client authentication required", 401)
            if not secrets.compare_digest(token_hash(client_secret), client.client_secret_hash):
                raise OAuthError("invalid_client", "client authentication failed", 401)
        return client

    # ----- authorization endpoint -----------------------------------------

    def validate_authorize_request(
        self, params: dict[str, Any], *, issuer: str
    ) -> AuthorizeRequest:
        client_id = str(params.get("client_id") or "")
        client = self._repo.get_client(client_id) if client_id else None
        if client is None or client.disabled_at is not None:
            raise OAuthError("invalid_client", "unknown client")
        redirect_uri = str(params.get("redirect_uri") or "")
        if not any(_redirect_uri_matches(reg, redirect_uri) for reg in client.redirect_uris):
            raise OAuthError("invalid_request", "redirect_uri is not registered for this client")
        if str(params.get("response_type") or "") != "code":
            raise OAuthError("unsupported_response_type", "response_type must be code")
        challenge = str(params.get("code_challenge") or "")
        method = str(params.get("code_challenge_method") or "")
        if method != "S256" or not _PKCE_CHALLENGE_RE.fullmatch(challenge):
            raise OAuthError("invalid_request", "PKCE S256 code_challenge is required")
        default_scope = client.scope or DEFAULT_SCOPE
        scopes = parse_scope(params.get("scope"), default=default_scope)
        client_scopes = set(client.scope.split())
        if client_scopes and not set(scopes) <= client_scopes:
            raise OAuthError("invalid_scope", "requested scope exceeds the client registration")
        expected_resource = self.resource_url(issuer)
        requested_resource = str(params.get("resource") or "").strip()
        if requested_resource and requested_resource != expected_resource:
            raise OAuthError("invalid_target", "unsupported resource")
        return AuthorizeRequest(
            client=client,
            redirect_uri=redirect_uri,
            scope=" ".join(scopes),
            state=str(params.get("state") or ""),
            code_challenge=challenge,
            resource=expected_resource,
        )

    def create_authorization_code(self, *, user_id: int, request: AuthorizeRequest) -> str:
        raw = "oac_code_" + secrets.token_urlsafe(32)
        self._repo.create_code(
            code_hash=token_hash(raw),
            client_id=request.client.client_id,
            user_id=int(user_id),
            redirect_uri=request.redirect_uri,
            scope=request.scope,
            code_challenge=request.code_challenge,
            code_challenge_method="S256",
            resource=request.resource,
            expires_at=int(time.time()) + AUTH_CODE_TTL_SECONDS,
        )
        return raw

    # ----- token endpoint -------------------------------------------------

    def exchange_authorization_code(
        self,
        *,
        client_id: str,
        code: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> dict[str, Any]:
        client = self._repo.get_client(client_id) if client_id else None
        if client is None or client.disabled_at is not None:
            raise OAuthError("invalid_client", "unknown client", 401)
        if "authorization_code" not in client.grant_types:
            raise OAuthError(
                "unauthorized_client", "authorization_code grant is not allowed for this client"
            )
        row = self._repo.get_code(token_hash(code)) if code else None
        if row is None or row.client_id != client_id or row.redirect_uri != redirect_uri:
            raise OAuthError("invalid_grant", "invalid authorization code")
        if not _PKCE_VERIFIER_RE.fullmatch(code_verifier or ""):
            raise OAuthError("invalid_grant", "invalid code_verifier")
        if not secrets.compare_digest(pkce_challenge(code_verifier), row.code_challenge):
            raise OAuthError("invalid_grant", "invalid code_verifier")
        if not self._repo.consume_code(row.code_hash):
            raise OAuthError("invalid_grant", "authorization code already used or expired")
        user_row = self._repos.user_repo.get(row.user_id)
        if user_row is None or int(user_row.disabled) or str(user_row.kind or "member") != "member":
            raise OAuthError("invalid_grant", "user not active")
        return self._issue_tokens(
            user_row=user_row,
            client_id=client_id,
            scope=row.scope,
            resource=row.resource,
            family_id=new_ulid(),
            issue_refresh="refresh_token" in client.grant_types,
        )

    def refresh_token_grant(self, *, client_id: str, refresh_token: str) -> dict[str, Any]:
        client = self._repo.get_client(client_id) if client_id else None
        if client is None or client.disabled_at is not None:
            raise OAuthError("invalid_client", "unknown client", 401)
        if "refresh_token" not in client.grant_types:
            raise OAuthError(
                "unauthorized_client", "refresh_token grant is not allowed for this client"
            )
        row: OAuthRefreshRow | None = (
            self._repo.get_refresh(token_hash(refresh_token)) if refresh_token else None
        )
        if row is None or row.client_id != client_id:
            raise OAuthError("invalid_grant", "invalid refresh token")
        now = int(time.time())
        if row.revoked_at is not None or row.expires_at <= now:
            raise OAuthError("invalid_grant", "refresh token expired or revoked")
        user_row = self._repos.user_repo.get(row.user_id)
        if user_row is None or int(user_row.disabled) or str(user_row.kind or "member") != "member":
            raise OAuthError("invalid_grant", "user not active")
        if (
            int(user_row.password_version) != row.password_version
            or int(user_row.mfa_version) != row.mfa_version
        ):
            self._repo.revoke_family(row.family_id, "credentials_changed")
            raise OAuthError("invalid_grant", "authorization revoked; please sign in again")
        if row.rotated_at is not None:
            # A rotated token came back: assume theft, kill the whole family.
            self._repo.revoke_family(row.family_id, "refresh_reuse")
            raise OAuthError("invalid_grant", "refresh token reuse detected")
        if not self._repo.mark_rotated(row.token_hash, now):
            self._repo.revoke_family(row.family_id, "refresh_reuse")
            raise OAuthError("invalid_grant", "refresh token reuse detected")
        return self._issue_tokens(
            user_row=user_row,
            client_id=client_id,
            scope=row.scope,
            resource=row.resource,
            family_id=row.family_id,
            issue_refresh=True,
        )

    def revoke(self, *, client_id: str, token: str) -> None:
        if not token:
            return
        row = self._repo.get_refresh(token_hash(token))
        if row is not None:
            if row.client_id == client_id:
                self._repo.revoke_family(row.family_id, "revoked_by_client")
            return
        secret = self._repos.secret_repo.get("jwt")
        if secret is None:
            return
        try:
            payload = decode_token(secret, token)
        except (InvalidToken, ValueError):
            return
        if payload.get("purpose") != "oauth" or payload.get("client_id") != client_id:
            return
        family_id = str(payload.get("family_id") or "")
        if family_id:
            self._repo.revoke_family(family_id, "revoked_by_client")

    # ----- internals ------------------------------------------------------

    def _issue_tokens(
        self,
        *,
        user_row: Any,
        client_id: str,
        scope: str,
        resource: str,
        family_id: str,
        issue_refresh: bool = True,
    ) -> dict[str, Any]:
        secret = self._repos.secret_repo.get("jwt")
        if secret is None:
            raise RuntimeError("jwt secret missing")
        access_token = sign_token(
            secret,
            sub=int(user_row.id),
            uname=str(user_row.username),
            role=str(user_row.role),
            purpose=PURPOSE_OAUTH,
            ttl_seconds=ACCESS_TOKEN_TTL_SECONDS,
            mfa_version=int(user_row.mfa_version),
            password_version=int(user_row.password_version),
            extra={
                "client_id": client_id,
                "oauth_scope": scope,
                "resource": resource,
                "family_id": family_id,
            },
        )
        result: dict[str, Any] = {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": ACCESS_TOKEN_TTL_SECONDS,
            "scope": scope,
        }
        # The refresh row doubles as the grant-family marker: the MCP resource
        # server checks it to invalidate access tokens when a family is revoked.
        # Clients without the refresh_token grant never receive the raw token.
        refresh_raw = "ort_" + secrets.token_urlsafe(32)
        self._repo.create_refresh(
            token_hash=token_hash(refresh_raw),
            family_id=family_id,
            client_id=client_id,
            user_id=int(user_row.id),
            scope=scope,
            resource=resource,
            password_version=int(user_row.password_version),
            mfa_version=int(user_row.mfa_version),
            expires_at=int(time.time()) + REFRESH_TOKEN_TTL_SECONDS,
        )
        if issue_refresh:
            result["refresh_token"] = refresh_raw
        return result
