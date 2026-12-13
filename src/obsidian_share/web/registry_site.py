"""``SiteProvider`` backed by a ``VaultRegistry`` (the real, hot-reloadable provider)."""

from __future__ import annotations

from collections.abc import Callable

from obsidian_share.vault.profiles import profile_for
from obsidian_share.vault.registry import VaultRegistry
from obsidian_share.vault.runtime import VaultRuntime
from obsidian_share.web.site import SiteSettings, VaultView


class RegistrySiteProvider:
    def __init__(
        self,
        registry: VaultRegistry,
        site: Callable[[], SiteSettings],
        *,
        multi_vault: bool | Callable[[], bool] = False,
    ) -> None:
        self._registry = registry
        self._site = site
        self._multi_vault = multi_vault

    @property
    def multi_vault(self) -> bool:
        return self._multi_vault() if callable(self._multi_vault) else self._multi_vault

    def site(self) -> SiteSettings:
        return self._site()

    @staticmethod
    def _view(runtime: VaultRuntime) -> VaultView:
        config = runtime.config
        landing = profile_for(config.kind).landing_path(wiki_dir=config.wiki_dir)
        return VaultView(slug=config.slug, name=config.name, index=runtime.index, landing_path=landing)

    def vault(self, slug: str | None) -> VaultView | None:
        runtime = self._registry.get(slug or self._registry.default_slug)
        if runtime is None or not runtime.config.enabled:
            return None
        return self._view(runtime)

    def vaults(self) -> list[VaultView]:
        return [self._view(r) for r in self._registry.runtimes() if r.config.enabled]
