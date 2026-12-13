"""Assemble the production application: database, registry, admin console and public site."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from pathlib import Path

from fastapi import FastAPI
from sqlalchemy import select

from obsidian_share.admin.state import AdminState
from obsidian_share.app import create_app
from obsidian_share.core.config import AppSettings
from obsidian_share.core.ratelimit import RateLimits
from obsidian_share.db.mapping import row_to_config
from obsidian_share.db.migrate import upgrade
from obsidian_share.db.models import Vault
from obsidian_share.mcp.server import mount_mcp
from obsidian_share.sync.credentials import DEFAULT_SECRETS_DIR
from obsidian_share.sync.gitcmd import GitRunner
from obsidian_share.vault.registry import VaultRegistry
from obsidian_share.vault.source import SourceError
from obsidian_share.web.registry_site import RegistrySiteProvider

log = logging.getLogger(__name__)
BOOTSTRAP_SLUG = "main"


def allowed_roots(settings: AppSettings) -> list[Path]:
    roots: list[Path] = []
    if settings.vaults_root is not None:
        roots.append(settings.vaults_root)
    if settings.vault_path is not None:
        roots.append(settings.vault_path.parent)
    return roots


def load_vaults(state: AdminState) -> None:
    """Load every vault stored in the database. One broken vault must never stop the others."""
    assert state.registry is not None
    registry = state.registry
    with state.sessions() as session:
        rows = list(session.scalars(select(Vault).order_by(Vault.created_at, Vault.slug)))
    for row in rows:
        try:
            config, warnings = row_to_config(row, state.box)
            registry.add_blocking(config, warnings)
        except SourceError as exc:
            log.warning("vault %s could not be loaded: %s", row.slug, exc.public_message)
        except Exception:
            log.exception("vault %s could not be loaded", row.slug)
            registry.record_failure(row.slug, "예기치 않은 오류로 불러오지 못했습니다 (서버 로그를 확인하세요)")
    default = next((row.slug for row in rows if row.is_default), None)
    if default is not None:
        registry.set_default(default)


def bootstrap_from_environment(state: AdminState) -> None:
    """First start only: register VAULT_PATH as the vault ``main`` so the site works immediately."""
    path = state.settings.vault_path
    if path is None:
        return
    with state.sessions() as session:
        if session.scalar(select(Vault.id).limit(1)) is not None:
            return
        if not path.is_dir():
            # registering it would make the mistake permanent: the bootstrap only runs while there is no vault
            log.warning("VAULT_PATH=%s is not a directory: no vault was registered. Fix it and restart (or add one in the console)", path)
            return
        session.add(Vault(slug=BOOTSTRAP_SLUG, name=path.name or BOOTSTRAP_SLUG, source_type="local", local_path=str(path.resolve()), is_default=True))
        session.commit()


def create_production_app(
    settings: AppSettings,
    *,
    runner_factory: Callable[[str], GitRunner] | None = None,
    url_validator: Callable[[str], str] | None = None,
    env: Mapping[str, str] | None = None,
    secrets_dir: Path | None = None,
) -> FastAPI:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    upgrade(settings.db_url)
    options: dict[str, object] = {}
    if runner_factory is not None:
        options["runner_factory"] = runner_factory
    if url_validator is not None:
        options["url_validator"] = url_validator
    registry = VaultRegistry(
        data_dir=settings.data_dir,
        allowed_roots=allowed_roots(settings),
        env=env,
        secrets_dir=secrets_dir or DEFAULT_SECRETS_DIR,
        **options,  # type: ignore[arg-type]
    )
    state = AdminState.create(settings, registry=registry)
    state.site_store.ensure()
    bootstrap_from_environment(state)
    load_vaults(state)
    provider = RegistrySiteProvider(registry, state.site, multi_vault=state.site_store.multi_vault)
    limits = RateLimits.from_settings(settings)
    app = create_app(provider, lifespan_hooks=registry, admin=state, limits=limits)
    mount_mcp(app, state, registry, limits)
    return app
