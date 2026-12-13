"""Append-only audit trail of security-relevant actions. Never put secrets in ``detail``."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import select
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

    def recent(self, limit: int = 20) -> list[AuditLog]:
        with self._factory() as session:
            return list(session.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(limit)))
