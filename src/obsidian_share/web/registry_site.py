"""``SiteProvider`` backed by a ``VaultRegistry`` (the real, hot-reloadable provider)."""

from __future__ import annotations

from collections.abc import Callable

from obsidian_share.vault.registry import VaultRegistry
from obsidian_share.vault.runtime import VaultRuntime
from obsidian_share.web.site import SiteSettings, VaultView


class RegistrySiteProvider:
    def __init__(
        self, registry: VaultRegistry, site: Callable[[], SiteSettings], *, multi_vault: bool = False
    ) -> None:
        self._registry = registry
        self._site = site
        self.multi_vault = multi_vault

    def site(self) -> SiteSettings:
        return self._site()

    @staticmethod
    def _view(runtime: VaultRuntime) -> VaultView:
        return VaultView(slug=runtime.config.slug, name=runtime.config.name, index=runtime.index)

    def vault(self, slug: str | None) -> VaultView | None:
        runtime = self._registry.get(slug or self._registry.default_slug)
        if runtime is None or not runtime.config.enabled:
            return None
        return self._view(runtime)

    def vaults(self) -> list[VaultView]:
        return [self._view(r) for r in self._registry.runtimes() if r.config.enabled]
