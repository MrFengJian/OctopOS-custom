"""OAuth 2.1 authorization server tables (clients, codes, refresh tokens)."""

from __future__ import annotations

import json
from dataclasses import dataclass

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import DbRow, now_ts


@dataclass(frozen=True)
class OAuthClientRow:
    client_id: str
    client_name: str
    client_secret_hash: str | None
    redirect_uris: tuple[str, ...]
    grant_types: tuple[str, ...]
    response_types: tuple[str, ...]
    token_endpoint_auth_method: str
    scope: str
    created_at: int
    created_ip: str
    disabled_at: int | None

    @classmethod
    def from_row(cls, r: DbRow) -> OAuthClientRow:
        return cls(
            client_id=str(r["client_id"]),
            client_name=str(r["client_name"] or ""),
            client_secret_hash=r["client_secret_hash"],
            redirect_uris=tuple(json.loads(r["redirect_uris_json"] or "[]")),
            grant_types=tuple(json.loads(r["grant_types_json"] or "[]")),
            response_types=tuple(json.loads(r["response_types_json"] or "[]")),
            token_endpoint_auth_method=str(r["token_endpoint_auth_method"] or "none"),
            scope=str(r["scope"] or ""),
            created_at=int(r["created_at"]),
            created_ip=str(r["created_ip"] or ""),
            disabled_at=r["disabled_at"],
        )


@dataclass(frozen=True)
class OAuthCodeRow:
    code_hash: str
    client_id: str
    user_id: int
    redirect_uri: str
    scope: str
    code_challenge: str
    code_challenge_method: str
    resource: str
    expires_at: int
    consumed_at: int | None
    created_at: int

    @classmethod
    def from_row(cls, r: DbRow) -> OAuthCodeRow:
        return cls(
            code_hash=str(r["code_hash"]),
            client_id=str(r["client_id"]),
            user_id=int(r["user_id"]),
            redirect_uri=str(r["redirect_uri"]),
            scope=str(r["scope"] or ""),
            code_challenge=str(r["code_challenge"]),
            code_challenge_method=str(r["code_challenge_method"] or "S256"),
            resource=str(r["resource"] or ""),
            expires_at=int(r["expires_at"]),
            consumed_at=r["consumed_at"],
            created_at=int(r["created_at"]),
        )


@dataclass(frozen=True)
class OAuthRefreshRow:
    token_hash: str
    family_id: str
    client_id: str
    user_id: int
    scope: str
    resource: str
    password_version: int
    mfa_version: int
    expires_at: int
    created_at: int
    rotated_at: int | None
    revoked_at: int | None
    revoked_reason: str

    @classmethod
    def from_row(cls, r: DbRow) -> OAuthRefreshRow:
        return cls(
            token_hash=str(r["token_hash"]),
            family_id=str(r["family_id"]),
            client_id=str(r["client_id"]),
            user_id=int(r["user_id"]),
            scope=str(r["scope"] or ""),
            resource=str(r["resource"] or ""),
            password_version=int(r["password_version"]),
            mfa_version=int(r["mfa_version"]),
            expires_at=int(r["expires_at"]),
            created_at=int(r["created_at"]),
            rotated_at=r["rotated_at"],
            revoked_at=r["revoked_at"],
            revoked_reason=str(r["revoked_reason"] or ""),
        )


@dataclass(frozen=True)
class OAuthConnectionRow:
    """One refresh-token family (one granted authorization) as seen by a user."""

    family_id: str
    client_id: str
    user_id: int
    username: str
    scope: str
    created_at: int
    expires_at: int
    revoked_at: int | None
    active: bool

    @classmethod
    def from_row(cls, r: DbRow) -> OAuthConnectionRow:
        revoked = r["revoked_at"]
        return cls(
            family_id=str(r["family_id"]),
            client_id=str(r["client_id"]),
            user_id=int(r["user_id"]),
            username=str(r["username"] or ""),
            scope=str(r["scope"] or ""),
            created_at=int(r["created_at"]),
            expires_at=int(r["expires_at"]),
            revoked_at=int(revoked) if revoked is not None else None,
            active=bool(int(r["active"] or 0)),
        )


class OAuthRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    # ----- clients --------------------------------------------------------

    def create_client(
        self,
        *,
        client_id: str,
        client_name: str,
        client_secret_hash: str | None,
        redirect_uris: list[str],
        grant_types: list[str],
        response_types: list[str],
        token_endpoint_auth_method: str,
        scope: str,
        created_ip: str = "",
    ) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO oauth_clients (client_id, client_name, client_secret_hash, "
                "redirect_uris_json, grant_types_json, response_types_json, "
                "token_endpoint_auth_method, scope, created_at, created_ip) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    client_id,
                    client_name,
                    client_secret_hash,
                    json.dumps(redirect_uris),
                    json.dumps(grant_types),
                    json.dumps(response_types),
                    token_endpoint_auth_method,
                    scope,
                    now_ts(),
                    created_ip,
                ),
            )

    def get_client(self, client_id: str) -> OAuthClientRow | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM oauth_clients WHERE client_id = ?", (client_id,)
            ).fetchone()
        return OAuthClientRow.from_row(row) if row is not None else None

    def list_clients(self) -> list[OAuthClientRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM oauth_clients ORDER BY created_at DESC, client_id"
            ).fetchall()
        return [OAuthClientRow.from_row(row) for row in rows]

    def set_client_disabled(self, client_id: str, disabled_at: int | None) -> bool:
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE oauth_clients SET disabled_at = ? WHERE client_id = ?",
                (disabled_at, client_id),
            )
            return int(cur.rowcount or 0) > 0

    def active_connection_counts(self, *, now: int | None = None) -> dict[str, int]:
        now = now_ts() if now is None else now
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT client_id, COUNT(DISTINCT family_id) AS count "
                "FROM oauth_refresh_tokens "
                "WHERE revoked_at IS NULL AND expires_at > ? "
                "GROUP BY client_id",
                (now,),
            ).fetchall()
        return {str(row["client_id"]): int(row["count"]) for row in rows}

    # ----- authorization codes -------------------------------------------

    def create_code(
        self,
        *,
        code_hash: str,
        client_id: str,
        user_id: int,
        redirect_uri: str,
        scope: str,
        code_challenge: str,
        code_challenge_method: str,
        resource: str,
        expires_at: int,
    ) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO oauth_authorization_codes (code_hash, client_id, user_id, "
                "redirect_uri, scope, code_challenge, code_challenge_method, resource, "
                "expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    code_hash,
                    client_id,
                    user_id,
                    redirect_uri,
                    scope,
                    code_challenge,
                    code_challenge_method,
                    resource,
                    expires_at,
                    now_ts(),
                ),
            )

    def get_code(self, code_hash: str) -> OAuthCodeRow | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM oauth_authorization_codes WHERE code_hash = ?",
                (code_hash,),
            ).fetchone()
        return OAuthCodeRow.from_row(row) if row is not None else None

    def consume_code(self, code_hash: str, now: int | None = None) -> bool:
        """Atomically mark a live, unconsumed code as used."""
        now = now_ts() if now is None else now
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE oauth_authorization_codes SET consumed_at = ? "
                "WHERE code_hash = ? AND consumed_at IS NULL AND expires_at > ?",
                (now, code_hash, now),
            )
            return int(cur.rowcount) > 0

    # ----- refresh tokens -------------------------------------------------

    def create_refresh(
        self,
        *,
        token_hash: str,
        family_id: str,
        client_id: str,
        user_id: int,
        scope: str,
        resource: str,
        password_version: int,
        mfa_version: int,
        expires_at: int,
    ) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO oauth_refresh_tokens (token_hash, family_id, client_id, "
                "user_id, scope, resource, password_version, mfa_version, expires_at, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    token_hash,
                    family_id,
                    client_id,
                    user_id,
                    scope,
                    resource,
                    password_version,
                    mfa_version,
                    expires_at,
                    now_ts(),
                ),
            )

    def get_refresh(self, token_hash: str) -> OAuthRefreshRow | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM oauth_refresh_tokens WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
        return OAuthRefreshRow.from_row(row) if row is not None else None

    def mark_rotated(self, token_hash: str, now: int | None = None) -> bool:
        """Single-use refresh rotation; False when already used/revoked/expired."""
        now = now_ts() if now is None else now
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE oauth_refresh_tokens SET rotated_at = ? "
                "WHERE token_hash = ? AND rotated_at IS NULL AND revoked_at IS NULL "
                "AND expires_at > ?",
                (now, token_hash, now),
            )
            return int(cur.rowcount) > 0

    def revoke_refresh(self, token_hash: str, reason: str, now: int | None = None) -> None:
        now = now_ts() if now is None else now
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE oauth_refresh_tokens SET revoked_at = COALESCE(revoked_at, ?), "
                "revoked_reason = CASE WHEN revoked_at IS NULL THEN ? ELSE revoked_reason END "
                "WHERE token_hash = ?",
                (now, reason, token_hash),
            )

    def revoke_family(self, family_id: str, reason: str, now: int | None = None) -> int:
        now = now_ts() if now is None else now
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE oauth_refresh_tokens SET revoked_at = COALESCE(revoked_at, ?), "
                "revoked_reason = CASE WHEN revoked_at IS NULL THEN ? ELSE revoked_reason END "
                "WHERE family_id = ?",
                (now, reason, family_id),
            )
            return int(cur.rowcount or 0)

    def revoke_client_families(self, client_id: str, reason: str, now: int | None = None) -> int:
        now = now_ts() if now is None else now
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE oauth_refresh_tokens SET revoked_at = COALESCE(revoked_at, ?), "
                "revoked_reason = CASE WHEN revoked_at IS NULL THEN ? ELSE revoked_reason END "
                "WHERE client_id = ? AND revoked_at IS NULL",
                (now, reason, client_id),
            )
            return int(cur.rowcount or 0)

    def revoke_user_families(self, user_id: int, reason: str, now: int | None = None) -> int:
        now = now_ts() if now is None else now
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE oauth_refresh_tokens SET revoked_at = COALESCE(revoked_at, ?), "
                "revoked_reason = CASE WHEN revoked_at IS NULL THEN ? ELSE revoked_reason END "
                "WHERE user_id = ? AND revoked_at IS NULL",
                (now, reason, user_id),
            )
            return int(cur.rowcount or 0)

    def revoke_user_family(
        self,
        family_id: str,
        user_id: int,
        reason: str,
        now: int | None = None,
    ) -> int:
        now = now_ts() if now is None else now
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE oauth_refresh_tokens SET revoked_at = COALESCE(revoked_at, ?), "
                "revoked_reason = CASE WHEN revoked_at IS NULL THEN ? ELSE revoked_reason END "
                "WHERE family_id = ? AND user_id = ?",
                (now, reason, family_id, user_id),
            )
            return int(cur.rowcount or 0)

    def list_connections(
        self,
        *,
        active_only: bool = True,
        client_id: str | None = None,
        user_id: int | None = None,
        limit: int = 200,
        now: int | None = None,
    ) -> list[OAuthConnectionRow]:
        now = now_ts() if now is None else now
        conditions: list[str] = []
        params: list[object] = []
        if active_only:
            conditions.append("r.revoked_at IS NULL AND r.expires_at > ?")
            params.append(now)
        if client_id:
            conditions.append("r.client_id = ?")
            params.append(client_id)
        if user_id is not None:
            conditions.append("r.user_id = ?")
            params.append(user_id)
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        sql = (
            "SELECT r.family_id, r.client_id, r.user_id, "
            "COALESCE(MAX(u.username), '') AS username, "
            "MIN(r.scope) AS scope, MIN(r.created_at) AS created_at, "
            "MAX(r.expires_at) AS expires_at, MAX(r.revoked_at) AS revoked_at, "
            "MAX(CASE WHEN r.revoked_at IS NULL AND r.expires_at > ? THEN 1 ELSE 0 END) AS active "
            "FROM oauth_refresh_tokens r LEFT JOIN users u ON u.id = r.user_id"
            f"{where} GROUP BY r.family_id, r.client_id, r.user_id "
            "ORDER BY created_at DESC LIMIT ?"
        )
        with self._db.connect() as conn:
            rows = conn.execute(sql, [now, *params, max(1, int(limit))]).fetchall()
        return [OAuthConnectionRow.from_row(row) for row in rows]

    # ----- cleanup --------------------------------------------------------

    def delete_expired_codes(self, *, before: int) -> int:
        with self._db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM oauth_authorization_codes WHERE expires_at <= ?",
                (before,),
            )
            return int(cur.rowcount or 0)

    def delete_stale_refresh_tokens(self, *, expired_before: int, revoked_before: int) -> int:
        with self._db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM oauth_refresh_tokens "
                "WHERE expires_at <= ? OR (revoked_at IS NOT NULL AND revoked_at <= ?)",
                (expired_before, revoked_before),
            )
            return int(cur.rowcount or 0)

    def family_is_active(self, family_id: str, *, now: int | None = None) -> bool:
        """Whether *family_id* still has an unrevoked, unexpired refresh token."""
        if not family_id:
            return False
        now = now_ts() if now is None else now
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM oauth_refresh_tokens WHERE family_id = ? "
                "AND revoked_at IS NULL AND expires_at > ? LIMIT 1",
                (family_id, now),
            ).fetchone()
        return row is not None
