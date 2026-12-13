"""Site-level settings and the vault provider seam used by the public web.

The public web only depends on the ``SiteProvider`` protocol. Tests and local runs use
``StaticSiteProvider``; the real app swaps in a DB-backed provider that hot-reloads
whatever the admin console changes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Protocol

from obsidian_share.vault.index import VaultIndex

THEME_PRESETS = ("obsidian", "minimal", "sepia", "nord")
DEFAULT_ACCENT = "#7c3aed"
_HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
_LOGO_URL = re.compile(r"/static/[\w./-]+|https://[^\s\"'<>\\]+")
_MODES = ("system", "light", "dark")


@dataclass(frozen=True)
class SiteSettings:
    """Theme and branding. Invalid values degrade to safe defaults instead of raising,
    because these values are interpolated into CSS and HTML attributes."""

    site_title: str = "Obsidian Share"
    preset: str = "obsidian"
    accent_color: str = DEFAULT_ACCENT
    default_mode: str = "system"
    footer_text: str = ""
    logo_url: str = ""

    @property
    def safe_preset(self) -> str:
        return self.preset if self.preset in THEME_PRESETS else "obsidian"

    @property
    def safe_accent(self) -> str:
        return self.accent_color if _HEX_COLOR.fullmatch(self.accent_color) else DEFAULT_ACCENT

    @property
    def safe_logo_url(self) -> str:
        return self.logo_url if _LOGO_URL.fullmatch(self.logo_url) else ""

    @property
    def safe_mode(self) -> str:
        return self.default_mode if self.default_mode in _MODES else "system"


@dataclass(frozen=True)
class VaultView:
    slug: str
    name: str
    index: VaultIndex
    version_label: str = field(default="")
    landing_path: str | None = None  # an LLM wiki shows this page on the home page


class SiteProvider(Protocol):
    @property
    def multi_vault(self) -> bool: ...

    def site(self) -> SiteSettings: ...

    def vault(self, slug: str | None) -> VaultView | None:
        """Return the vault for ``slug`` or the default vault when ``slug`` is None."""

    def vaults(self) -> list[VaultView]: ...


@dataclass
class StaticSiteProvider:
    vaults_by_slug: dict[str, VaultView]
    default_slug: str
    multi_vault: bool = False
    site_settings: SiteSettings = field(default_factory=SiteSettings)

    def __init__(
        self,
        *,
        vaults: dict[str, VaultView],
        default_slug: str,
        multi_vault: bool = False,
        site: SiteSettings | None = None,
    ) -> None:
        self.vaults_by_slug = vaults
        self.default_slug = default_slug
        self.multi_vault = multi_vault
        self.site_settings = site or SiteSettings()

    def site(self) -> SiteSettings:
        return self.site_settings

    def vault(self, slug: str | None) -> VaultView | None:
        return self.vaults_by_slug.get(slug or self.default_slug)

    def vaults(self) -> list[VaultView]:
        return list(self.vaults_by_slug.values())
