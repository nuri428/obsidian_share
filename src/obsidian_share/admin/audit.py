"""Append-only audit trail of security-relevant actions. Never put secrets in ``detail``."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from obsidian_share.db.models import AuditLog, utcnow

_MAX = {"actor": 100, "action": 64, "target": 200, "ip": 64}


def _clip(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    return "".join(ch if ch.isprintable() else " " for ch in value)[:limit]


class AuditService:
    def __init__(self, factory: sessionmaker[Session], clock: Callable[[], datetime] = utcnow) -> None:
        self._factory = factory
        self._clock = clock

    def record(
        self,
        actor: str,
        action: str,
        *,
        target: str | None = None,
        detail: dict[str, Any] | None = None,
        ip: str | None = None,
        session: Session | None = None,
    ) -> None:
        row = AuditLog(
            at=self._clock(),
            actor=_clip(actor, _MAX["actor"]) or "unknown",
            action=_clip(action, _MAX["action"]) or "unknown",
            target=_clip(target, _MAX["target"]),
            detail=detail,
            ip=_clip(ip, _MAX["ip"]),
        )
        if session is not None:  # join the caller's transaction (the action and its audit row commit together)
            session.add(row)
            return
        with self._factory() as own:
            own.add(row)
            own.commit()

    async def arecord(self, actor: str, action: str, **kwargs: Any) -> None:
        """``record`` for async handlers: SQLite is blocking and must not run on the event loop."""
        await asyncio.to_thread(self.record, actor, action, **kwargs)

    def recent(self, limit: int = 20) -> list[AuditLog]:
        with self._factory() as session:
            return list(session.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(limit)))

    def search(self, *, page: int, per_page: int = 50, action_prefix: str = "") -> tuple[list[AuditLog], int, int]:
        """(rows, page actually shown, page count). ``page`` is clamped into range."""
        prefix = action_prefix.strip()[: _MAX["action"]]
        statement = select(AuditLog)
        counting = select(func.count()).select_from(AuditLog)
        if prefix:
            escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            condition = AuditLog.action.like(escaped + "%", escape="\\")
            statement, counting = statement.where(condition), counting.where(condition)
        with self._factory() as session:
            total = session.scalar(counting) or 0
            pages = max(1, -(-total // per_page))
            shown = min(max(page, 1), pages)
            rows = session.scalars(statement.order_by(AuditLog.id.desc()).limit(per_page).offset((shown - 1) * per_page))
            return list(rows), shown, pages
