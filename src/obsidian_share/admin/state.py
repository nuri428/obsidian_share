"""Everything the admin console needs, created once at startup."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from obsidian_share.admin.audit import AuditService
from obsidian_share.admin.auth import AuthService
from obsidian_share.admin.site_store import SiteStore
from obsidian_share.admin.tokens import TokenService
from obsidian_share.admin.users import UserService
from obsidian_share.core.config import AppSettings
from obsidian_share.core.crypto import SecretBox
from obsidian_share.db.session import make_engine, make_session_factory
from obsidian_share.vault.registry import VaultRegistry
from obsidian_share.web.site import SiteSettings


@dataclass
class AdminState:
    settings: AppSettings
    engine: Engine
    sessions: sessionmaker[Session]
    auth: AuthService
    audit: AuditService
    box: SecretBox
    site: Callable[[], SiteSettings]
    site_store: SiteStore
    users: UserService
    tokens: TokenService
    registry: VaultRegistry | None = None

    @classmethod
    def create(
        cls,
        settings: AppSettings,
        *,
        site: Callable[[], SiteSettings] | None = None,
        registry: VaultRegistry | None = None,
    ) -> AdminState:
        engine = make_engine(settings.db_url)
        factory = make_session_factory(engine)
        site_store = SiteStore(factory)
        previous = [key.get_secret_value() for key in settings.secret_key_previous]
        return cls(
            settings=settings,
            engine=engine,
            sessions=factory,
            auth=AuthService(factory, settings),
            audit=AuditService(factory),
            box=SecretBox(settings.secret_key.get_secret_value(), previous),
            site=site or site_store.get,
            site_store=site_store,
            users=UserService(factory),
            tokens=TokenService(factory),
            registry=registry,
        )

    @property
    def trusted_proxies(self) -> tuple[str, ...]:
        return tuple(part.strip() for part in self.settings.trusted_proxies.split(",") if part.strip())

    def setup_open(self) -> bool:
        """First-run setup exists only while a SETUP_TOKEN is configured and nobody has an account."""
        return self.settings.setup_token is not None and not self.auth.has_users()
