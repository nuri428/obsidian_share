"""User administration.

The "never leave the system without an active administrator" rule is enforced INSIDE each SQL
statement (``... AND EXISTS(another active admin)``), not by a separate count beforehand: with a
check-then-update two admins demoting each other at the same moment would both pass the check and
leave zero admins. A refused statement simply updates zero rows.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from sqlalchemy import and_, delete, exists, literal, not_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from obsidian_share.admin.auth import username_key, validate_username
from obsidian_share.core import security
from obsidian_share.db.models import ApiToken, AuthSession, User, utcnow
from obsidian_share.db.session import rows_affected

ROLES = ("admin", "operator")
LAST_ADMIN = "마지막 관리자는 강등·비활성화·삭제할 수 없습니다. 먼저 다른 관리자를 만드세요"
SELF = "본인의 역할·활성 상태·계정은 여기서 바꿀 수 없습니다"
NOT_FOUND = "사용자를 찾을 수 없습니다"


class UserError(ValueError):
    """A refused user operation; the message is safe to show to the admin."""


class UserService:
    def __init__(self, factory: sessionmaker[Session], clock: Callable[[], datetime] = utcnow) -> None:
        self._factory = factory
        self._clock = clock

    # ---- reading -------------------------------------------------------------------------
    def list(self) -> list[User]:
        with self._factory() as session:
            return list(session.scalars(select(User).order_by(User.username_key)))

    def get(self, user_id: str) -> User | None:
        with self._factory() as session:
            return session.get(User, user_id)

    # ---- create ----------------------------------------------------------------------------------
    def create(self, username: str, role: str, password: str) -> User:
        name = validate_username(username)
        if role not in ROLES:
            raise UserError("역할이 올바르지 않습니다")
        security.validate_password(password, username=name)
        user = User(
            username=name, username_key=username_key(name), password_hash=security.hash_password(password),
            role=role, must_change_password=True,
        )
        with self._factory() as session:
            session.add(user)
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                raise UserError("이미 같은 사용자명이 있습니다") from None
            return user

    # ---- guarded changes ------------------------------------------------------------------------------
    @staticmethod
    def _other_active_admin(user_id: str) -> ColumnElement[bool]:
        return exists().where(User.role == "admin", User.is_active.is_(True), User.id != user_id)

    @classmethod
    def _may_lose_admin(cls, user_id: str) -> ColumnElement[bool]:
        """True unless the target is an active admin AND nobody else is."""
        is_active_admin = and_(User.role == "admin", User.is_active.is_(True))
        return or_(not_(is_active_admin), cls._other_active_admin(user_id))

    @staticmethod
    def _refuse(session: Session, user_id: str) -> UserError:
        session.rollback()
        return UserError(LAST_ADMIN if session.get(User, user_id) is not None else NOT_FOUND)

    def _no_self(self, user_id: str, actor_id: str) -> None:
        if user_id == actor_id:
            raise UserError(SELF)

    def set_role(self, user_id: str, role: str, *, actor_id: str) -> None:
        if role not in ROLES:
            raise UserError("역할이 올바르지 않습니다")
        self._no_self(user_id, actor_id)
        with self._factory() as session:
            user = session.get(User, user_id)
            if user is None:
                raise UserError(NOT_FOUND)
            if user.role == role:
                return
            guard = literal(True) if role == "admin" else self._may_lose_admin(user_id)
            if not rows_affected(session.execute(update(User).where(User.id == user_id, guard).values(role=role))):
                raise self._refuse(session, user_id)
            session.execute(delete(AuthSession).where(AuthSession.user_id == user_id))
            session.commit()

    def set_active(self, user_id: str, active: bool, *, actor_id: str) -> None:
        self._no_self(user_id, actor_id)
        with self._factory() as session:
            guard = literal(True) if active else self._may_lose_admin(user_id)
            changed = rows_affected(session.execute(update(User).where(User.id == user_id, guard).values(is_active=active)))
            if not changed:
                raise self._refuse(session, user_id)
            if not active:
                session.execute(delete(AuthSession).where(AuthSession.user_id == user_id))
            session.commit()

    def reset_password(self, user_id: str, password: str, *, actor_id: str) -> None:
        self._no_self(user_id, actor_id)
        with self._factory() as session:
            user = session.get(User, user_id)
            if user is None:
                raise UserError(NOT_FOUND)
            security.validate_password(password, username=user.username)
            user.password_hash = security.hash_password(password)
            user.password_changed_at = self._clock()
            user.must_change_password = True
            session.execute(delete(AuthSession).where(AuthSession.user_id == user_id))
            # a reset usually means "this account may be compromised": tokens the holder minted must die too
            session.execute(update(ApiToken).where(ApiToken.user_id == user_id, ApiToken.revoked_at.is_(None)).values(revoked_at=self._clock()))
            session.commit()

    def delete(self, user_id: str, *, actor_id: str) -> None:
        self._no_self(user_id, actor_id)
        with self._factory() as session:
            if not rows_affected(session.execute(delete(User).where(User.id == user_id, self._may_lose_admin(user_id)))):
                raise self._refuse(session, user_id)
            session.commit()  # sessions and tokens go with the row (ON DELETE CASCADE)
