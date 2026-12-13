"""Site-wide theme settings: a one-row table with an in-process cache.

Writes go through this object, so the cache is invalidated on every update (the app runs as a
single process; see the architecture notes).
"""

from __future__ import annotations

import threading

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from obsidian_share.admin.forms import ThemeInput
from obsidian_share.db.models import SiteSettingsRow
from obsidian_share.web.site import SiteSettings


class SiteStore:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory
        self._lock = threading.Lock()
        self._cached: tuple[SiteSettings, bool] | None = None

    def ensure(self) -> None:
        with self._factory() as session:
            if session.get(SiteSettingsRow, 1) is None:
                session.add(SiteSettingsRow(id=1))
                try:
                    session.commit()
                except IntegrityError:  # another process created it first
                    session.rollback()

    def _load(self) -> tuple[SiteSettings, bool]:
        with self._lock:
            if self._cached is None:
                with self._factory() as session:
                    row = session.get(SiteSettingsRow, 1) or SiteSettingsRow(id=1)
                    self._cached = (
                        SiteSettings(
                            site_title=row.site_title or "Obsidian Share",
                            preset=row.preset,
                            accent_color=row.accent_color,
                            default_mode=row.default_mode,
                            footer_text=row.footer_text,
                            logo_url=row.logo_url,
                        ),
                        bool(row.multi_vault),
                    )
            return self._cached

    def get(self) -> SiteSettings:
        return self._load()[0]

    def multi_vault(self) -> bool:
        return self._load()[1]

    def update(self, theme: ThemeInput) -> list[str]:
        """Persist validated theme input; returns the names of the fields that changed."""
        changed: list[str] = []
        with self._factory() as session:
            row = session.get(SiteSettingsRow, 1)
            if row is None:
                row = SiteSettingsRow(id=1)
                session.add(row)
                session.flush()
            for field in ("site_title", "preset", "accent_color", "default_mode", "footer_text", "logo_url"):
                value = getattr(theme, field)
                if getattr(row, field) != value:
                    setattr(row, field, value)
                    changed.append(field)
            if theme.multi_vault is not None and row.multi_vault != theme.multi_vault:
                row.multi_vault = theme.multi_vault
                changed.append("multi_vault")
            session.commit()
        with self._lock:
            self._cached = None
        return changed
