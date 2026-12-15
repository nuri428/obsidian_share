"""SQLAlchemy models. Everything an admin can change at runtime lives here.

Design notes that the rest of the code relies on:

* an API token's vault range is an explicit association table with ON DELETE CASCADE: there is no
  "all vaults" value, and deleting a vault removes it from every token's range
* ids are random UUID hex (never reused), so a stale reference can never match a new vault
* only hashes of session ids and API tokens are stored
* the credential is stored encrypted (``SecretBox``); the column never holds plaintext
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, ClassVar

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Table,
    Text,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.sql import expression
from sqlalchemy.types import TypeDecorator


class UTCDateTime(TypeDecorator[datetime]):
    """Timezone-aware UTC in Python, naive UTC in SQLite (which has no time zones)."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetimes are not accepted: use timezone-aware UTC")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return value.replace(tzinfo=UTC) if value is not None else None


def new_id() -> str:
    return uuid.uuid4().hex


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    """Declarative base. JSON columns are declared explicitly with ``mapped_column(JSON)``."""


class User(Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint("role IN ('admin', 'operator')", name="ck_users_role"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    username: Mapped[str] = mapped_column(String(64))
    username_key: Mapped[str] = mapped_column(String(64), unique=True)  # casefolded, for lookups
    password_hash: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(String(16))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # True after an admin set/reset the password: the user must choose their own before doing anything
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False, server_default=expression.false())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    password_changed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    sessions: Mapped[list[AuthSession]] = relationship(back_populates="user", cascade="all, delete-orphan", passive_deletes=True)
    tokens: Mapped[list[ApiToken]] = relationship(back_populates="user", cascade="all, delete-orphan", passive_deletes=True)


class AuthSession(Base):
    __tablename__ = "auth_sessions"

    id_hash: Mapped[str] = mapped_column(String(64), primary_key=True)  # sha256 of the cookie value
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    ip: Mapped[str | None] = mapped_column(String(64), default=None)
    user_agent: Mapped[str | None] = mapped_column(String(256), default=None)

    user: Mapped[User] = relationship(back_populates="sessions")


class LoginThrottle(Base):
    """Failed-login counters keyed by ``u:<username>`` and ``ip:<address>`` (existing or not)."""

    __tablename__ = "login_throttle"

    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    failures: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


api_token_vaults = Table(
    "api_token_vaults",
    Base.metadata,
    Column("token_id", ForeignKey("api_tokens.id", ondelete="CASCADE"), primary_key=True),
    Column("vault_id", ForeignKey("vaults.id", ondelete="CASCADE"), primary_key=True),
)


class Vault(Base):
    __tablename__ = "vaults"
    __table_args__ = (
        CheckConstraint("source_type IN ('local', 'clone')", name="ck_vaults_source_type"),
        CheckConstraint("default_policy IN ('opt_in', 'opt_out')", name="ck_vaults_policy"),
        CheckConstraint("sync_owner IN ('server', 'external')", name="ck_vaults_sync_owner"),
        CheckConstraint("kind IN ('obsidian', 'llm_wiki')", name="ck_vaults_kind"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    slug: Mapped[str] = mapped_column(String(41), unique=True)
    name: Mapped[str] = mapped_column(String(100))
    source_type: Mapped[str] = mapped_column(String(8))
    local_path: Mapped[str | None] = mapped_column(Text, default=None)
    git_url: Mapped[str | None] = mapped_column(Text, default=None)
    branch: Mapped[str] = mapped_column(String(100), default="main")
    remote: Mapped[str] = mapped_column(String(31), default="origin")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    auto_sync: Mapped[bool] = mapped_column(Boolean, default=True)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    credential_enc: Mapped[str | None] = mapped_column(Text, default=None)

    pull_interval: Mapped[float] = mapped_column(Float, default=60.0)
    push_debounce: Mapped[float] = mapped_column(Float, default=5.0)
    auto_push: Mapped[bool] = mapped_column(Boolean, default=True)
    sync_owner: Mapped[str] = mapped_column(String(8), default="server")
    max_push_attempts: Mapped[int] = mapped_column(Integer, default=3)
    retry_backoff: Mapped[float] = mapped_column(Float, default=2.0)
    max_delete_ratio: Mapped[float] = mapped_column(Float, default=0.5)
    min_files_for_delete_guard: Mapped[int] = mapped_column(Integer, default=10)
    watch_external: Mapped[bool] = mapped_column(Boolean, default=False, server_default=expression.false())

    # vault kind (see vault/profiles.py) and, for an llm_wiki, the folder that is published
    kind: Mapped[str] = mapped_column(String(16), default="obsidian", server_default="obsidian")
    wiki_dir: Mapped[str] = mapped_column(String(100), default="wiki", server_default="wiki")

    default_policy: Mapped[str] = mapped_column(String(8), default="opt_in")
    frontmatter_keys: Mapped[list[str]] = mapped_column(JSON, default=lambda: ["publish"])
    public_tags: Mapped[list[str]] = mapped_column(JSON, default=lambda: ["public", "publish"])
    private_tags: Mapped[list[str]] = mapped_column(JSON, default=lambda: ["private", "draft"])
    include_globs: Mapped[list[str]] = mapped_column(JSON, default=list)
    exclude_globs: Mapped[list[str]] = mapped_column(JSON, default=lambda: [".obsidian/**", "templates/**"])

    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class ApiToken(Base):
    __tablename__ = "api_tokens"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(100))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    prefix: Mapped[str] = mapped_column(String(16))
    scopes: Mapped[list[str]] = mapped_column(JSON)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    user: Mapped[User] = relationship(back_populates="tokens")
    vaults: Mapped[list[Vault]] = relationship(secondary=api_token_vaults, passive_deletes=True)


class OAuthClient(Base):
    """A dynamically registered OAuth client (RFC 7591). Public clients only (PKCE, no secret): ``info`` is the
    registration document as the MCP SDK parsed it, with the redirect URIs already checked against the allowlist."""

    __tablename__ = "oauth_clients"

    client_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    info: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class OAuthGrant(Base):
    """One consent: what an administrator allowed a client to do, and the refresh token that renews it.

    Only hashes are stored. ``prev_refresh_hash`` is the token that was just rotated away: presenting it again means
    the refresh token leaked (or the client replayed it), so the whole grant and its current access token are revoked.
    ``access_token_id`` is the ApiToken the grant last issued; revoking that token in the console ends the grant."""

    __tablename__ = "oauth_grants"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    client_id: Mapped[str] = mapped_column(ForeignKey("oauth_clients.client_id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    scopes: Mapped[list[str]] = mapped_column(JSON)
    vault_slugs: Mapped[list[str]] = mapped_column(JSON)
    resource: Mapped[str | None] = mapped_column(String(300), default=None)
    refresh_hash: Mapped[str] = mapped_column(String(64), unique=True)
    prev_refresh_hash: Mapped[str | None] = mapped_column(String(64), default=None)
    access_token_id: Mapped[str | None] = mapped_column(String(32), default=None)
    refresh_expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)


class SiteSettingsRow(Base):
    __tablename__ = "site_settings"
    __table_args__ = (CheckConstraint("id = 1", name="ck_site_settings_singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    site_title: Mapped[str] = mapped_column(String(100), default="Obsidian Share")
    preset: Mapped[str] = mapped_column(String(16), default="obsidian")
    accent_color: Mapped[str] = mapped_column(String(7), default="#7c3aed")
    default_mode: Mapped[str] = mapped_column(String(8), default="system")
    footer_text: Mapped[str] = mapped_column(String(300), default="")
    logo_url: Mapped[str] = mapped_column(String(500), default="")
    multi_vault: Mapped[bool] = mapped_column(Boolean, default=False)


class AuditLog(Base):
    __tablename__ = "audit_log"
    # ids are never reused; the annotation is SQLAlchemy's documented declarative form (pyright flags the override)
    __table_args__: ClassVar[dict[str, Any]] = {"sqlite_autoincrement": True}  # pyright: ignore[reportIncompatibleVariableOverride]

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(100))
    action: Mapped[str] = mapped_column(String(64))
    target: Mapped[str | None] = mapped_column(String(200), default=None)
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    ip: Mapped[str | None] = mapped_column(String(64), default=None)
