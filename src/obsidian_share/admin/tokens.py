"""API tokens for MCP clients.

* the plaintext is returned exactly once, at creation; only its sha256 and a short display prefix
  are stored, so a database copy cannot authenticate (``verify`` hashes what it is given)
* the vault range is an explicit, non-empty list: there is no "all vaults" token, and deleting a
  vault shrinks every token's range (association table with ON DELETE CASCADE)
* ``verify`` is what stage 6's MCP layer calls on EVERY request, so revocation, expiry, the owner
  being deactivated and a vanished vault range all take effect immediately
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload, sessionmaker

from obsidian_share.core.security import API_TOKEN_PREFIX, generate_api_token, hash_token
from obsidian_share.db.models import ApiToken, User, Vault, utcnow

VALID_SCOPES = ("read", "write")
MAX_TOKENS_PER_USER = 50
MAX_EXPIRY_DAYS = 3650
LAST_USED_INTERVAL = timedelta(minutes=1)
MAX_TOKEN_LENGTH = 128
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class TokenError(ValueError):
    """A refused token operation; the message is safe to show to the admin."""


@dataclass(frozen=True)
class TokenView:
    id: str
    name: str
    prefix: str
    owner: str
    owner_id: str
    scopes: tuple[str, ...]
    vaults: tuple[str, ...]
    created_at: datetime
    expires_at: datetime | None
    last_used_at: datetime | None
    status: str  # active | expired | revoked


@dataclass(frozen=True)
class TokenInfo:
    token_id: str
    name: str
    prefix: str
    owner_id: str
    owner: str
    scopes: frozenset[str]
    vault_slugs: frozenset[str]

    def allows(self, slug: str, scope: str) -> bool:
        return slug in self.vault_slugs and scope in self.scopes


class TokenService:
    def __init__(self, factory: sessionmaker[Session], clock: Callable[[], datetime] = utcnow) -> None:
        self._factory = factory
        self._clock = clock

    @staticmethod
    def _status(row: ApiToken, now: datetime) -> str:
        if row.revoked_at is not None:
            return "revoked"
        return "expired" if row.expires_at is not None and row.expires_at <= now else "active"

    def _view(self, row: ApiToken, now: datetime) -> TokenView:
        return TokenView(
            id=row.id, name=row.name, prefix=row.prefix, owner=row.user.username, owner_id=row.user_id,
            scopes=tuple(sorted(row.scopes)), vaults=tuple(sorted(v.slug for v in row.vaults)),
            created_at=row.created_at, expires_at=row.expires_at, last_used_at=row.last_used_at,
            status=self._status(row, now),
        )

    # ---- create -------------------------------------------------------------------------------
    def create(
        self,
        owner_id: str,
        *,
        name: str,
        scopes: Sequence[str],
        vault_slugs: Sequence[str],
        expires_in_days: int | None,
        expires_in: timedelta | None = None,
    ) -> tuple[str, TokenView]:
        name = name.strip()
        if not name or len(name) > 100 or _CONTROL.search(name):
            raise TokenError("토큰 이름은 1~100자여야 합니다")
        wanted_scopes = sorted(set(scopes))
        if not wanted_scopes or any(s not in VALID_SCOPES for s in wanted_scopes):
            raise TokenError("권한 범위는 read, write 중에서 하나 이상 선택해야 합니다")
        slugs = sorted(set(vault_slugs))
        if not slugs:
            raise TokenError("토큰이 접근할 볼트를 하나 이상 선택해야 합니다 ('모든 볼트' 토큰은 없습니다)")
        if expires_in is not None and expires_in <= timedelta(0):
            raise TokenError("만료 시간은 0보다 커야 합니다")
        if expires_in_days is not None and not 1 <= expires_in_days <= MAX_EXPIRY_DAYS:
            raise TokenError(f"만료일은 1~{MAX_EXPIRY_DAYS}일이어야 합니다")
        now = self._clock()
        plain, prefix, digest = generate_api_token()
        with self._factory() as session:
            owner = session.get(User, owner_id)
            if owner is None:
                raise TokenError("사용자를 찾을 수 없습니다")
            if "write" in wanted_scopes and owner.role != "admin":
                raise TokenError("쓰기(write) 토큰은 관리자만 발급할 수 있습니다. operator는 read 토큰만 만들 수 있습니다")
            vaults = list(session.scalars(select(Vault).where(Vault.slug.in_(slugs))))
            if len(vaults) != len(slugs):
                raise TokenError("존재하지 않는 볼트가 포함되어 있습니다")
            active = session.scalar(
                select(func.count()).select_from(ApiToken).where(
                    ApiToken.user_id == owner_id, ApiToken.revoked_at.is_(None),
                    (ApiToken.expires_at.is_(None)) | (ApiToken.expires_at > now),
                )
            )
            if (active or 0) >= MAX_TOKENS_PER_USER:
                raise TokenError(f"사용자당 활성 토큰은 최대 {MAX_TOKENS_PER_USER}개입니다. 안 쓰는 토큰을 폐기하세요")
            row = ApiToken(
                name=name, user_id=owner_id, token_hash=digest, prefix=prefix, scopes=wanted_scopes,
                expires_at=now + expires_in if expires_in is not None else (now + timedelta(days=expires_in_days) if expires_in_days else None),
                created_at=now, vaults=vaults,
            )
            session.add(row)
            session.commit()
            return plain, self._view(row, now)

    def vault_slugs(self) -> list[str]:
        with self._factory() as session:
            return list(session.scalars(select(Vault.slug).order_by(Vault.slug)))

    # ---- list / revoke -----------------------------------------------------------------------------
    def list_tokens(self, owner_id: str | None) -> list[TokenView]:
        now = self._clock()
        statement = select(ApiToken).options(joinedload(ApiToken.user), joinedload(ApiToken.vaults)).order_by(ApiToken.created_at.desc())
        if owner_id is not None:
            statement = statement.where(ApiToken.user_id == owner_id)
        with self._factory() as session:
            return [self._view(row, now) for row in session.scalars(statement).unique()]

    def revoke(self, token_id: str, *, by_user_id: str, is_admin: bool) -> bool:
        """Revoke a token. Administrators may revoke any; others only their own. Idempotent."""
        with self._factory() as session:
            row = session.get(ApiToken, token_id)
            if row is None or not (is_admin or row.user_id == by_user_id):
                return False
            if row.revoked_at is None:
                row.revoked_at = self._clock()
                session.commit()
            return True

    # ---- verify (called per MCP request) ---------------------------------------------------------------
    def verify(self, plain: str) -> TokenInfo | None:
        if (
            not plain or len(plain) > MAX_TOKEN_LENGTH or not plain.startswith(API_TOKEN_PREFIX)
            or not plain.isascii() or _CONTROL.search(plain)
        ):
            return None
        now = self._clock()
        with self._factory() as session:
            row = session.scalar(
                select(ApiToken).options(joinedload(ApiToken.user), joinedload(ApiToken.vaults)).where(ApiToken.token_hash == hash_token(plain))
            )
            reachable = frozenset(v.slug for v in row.vaults if v.enabled) if row is not None else frozenset()
            if row is None or self._status(row, now) != "active" or not row.user.is_active or not reachable:
                return None
            # a demoted administrator's old write tokens must not keep working
            scopes = frozenset(row.scopes) - (frozenset() if row.user.role == "admin" else frozenset({"write"}))
            if row.last_used_at is None or now - row.last_used_at >= LAST_USED_INTERVAL:
                row.last_used_at = now
                session.commit()
            return TokenInfo(
                token_id=row.id, name=row.name, prefix=row.prefix, owner_id=row.user_id, owner=row.user.username,
                scopes=scopes, vault_slugs=reachable,
            )
