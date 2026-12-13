"""Admin authentication: first-run setup, login with throttling, sessions, password change."""

from __future__ import annotations

import re
import secrets
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from itsdangerous import BadSignature, TimestampSigner, URLSafeTimedSerializer
from sqlalchemy import Boolean, delete, exists, func, insert, literal, select
from sqlalchemy.orm import Session, sessionmaker

from obsidian_share.core import security
from obsidian_share.core.config import AppSettings
from obsidian_share.core.crypto import derive_fernet_key
from obsidian_share.db.models import AuthSession, LoginThrottle, User, UTCDateTime, new_id, utcnow

IDLE_TIMEOUT = timedelta(hours=2)
ABSOLUTE_TIMEOUT = timedelta(hours=12)
TOUCH_INTERVAL = timedelta(seconds=60)
THROTTLE_DECAY = timedelta(days=1)
MAX_LOCK_SECONDS = 900
BASE_LOCK_SECONDS = 30
USER_IP_THRESHOLD = 5
IP_THRESHOLD = 30
LOGIN_CSRF_MAX_AGE = 3600
MAX_USERNAME = 64
_USERNAME = re.compile(r"[\w.@-]+")


@dataclass(frozen=True)
class LoginOutcome:
    ok: bool
    session_id: str | None = None
    reason: str | None = None  # "invalid": deliberately the only failure reason (no enumeration)


@dataclass(frozen=True)
class SessionInfo:
    user_id: str
    username: str
    role: str
    csrf_token: str
    session_hash: str
    must_change_password: bool = False


def _clock_serializer(secret: bytes, clock: Callable[[], datetime]) -> URLSafeTimedSerializer:
    """itsdangerous stamps and checks time inside the *signer*, so that is where the injectable
    clock must go (overriding the serializer's get_timestamp has no effect)."""

    class ClockSigner(TimestampSigner):
        def get_timestamp(self) -> int:
            return int(clock().timestamp())

    return URLSafeTimedSerializer(secret, salt="login-csrf", signer=ClockSigner)


def normalise_username(username: str) -> str:
    return unicodedata.normalize("NFC", username).strip()


def username_key(username: str) -> str:
    return normalise_username(username).casefold()[:MAX_USERNAME]


def validate_username(username: str) -> str:
    cleaned = normalise_username(username)
    if not cleaned or len(cleaned) > MAX_USERNAME or not _USERNAME.fullmatch(cleaned):
        raise ValueError("사용자명은 1~64자의 글자, 숫자, '.', '_', '-', '@'만 쓸 수 있습니다")
    return cleaned


class AuthService:
    def __init__(
        self,
        factory: sessionmaker[Session],
        settings: AppSettings,
        *,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._factory = factory
        self._clock = clock
        key = derive_fernet_key(settings.secret_key.get_secret_value(), info=b"login-csrf")
        self._csrf = _clock_serializer(key, clock)

    # ---- first run -----------------------------------------------------------------------
    def has_users(self) -> bool:
        with self._factory() as session:
            return bool(session.scalar(select(func.count()).select_from(User)))

    def create_first_admin(self, username: str, password: str) -> User | None:
        """Create the first administrator, or return None if anyone already exists.

        One ``INSERT … SELECT … WHERE NOT EXISTS`` statement: a separate "count, then insert" would
        let two simultaneous setups both see an empty table and create two admins.
        """
        name = validate_username(username)
        security.validate_password(password, username=name)
        now = self._clock()
        statement = insert(User).from_select(
            ["id", "username", "username_key", "password_hash", "role", "is_active", "created_at", "password_changed_at"],
            select(
                literal(new_id()), literal(name), literal(username_key(name)),
                literal(security.hash_password(password)), literal("admin"), literal(True, Boolean()),
                literal(now, UTCDateTime()), literal(now, UTCDateTime()),
            ).where(~exists(select(User.id))),
        )
        with self._factory() as session:
            created = session.execute(statement).rowcount
            session.commit()
            if not created:
                return None
            return session.scalar(select(User).where(User.username_key == username_key(name)))

    # ---- throttling ---------------------------------------------------------------------------
    @staticmethod
    def _keys(user_key: str, ip: str) -> list[tuple[str, int]]:
        return [(f"ui:{user_key}|{ip}"[:160], USER_IP_THRESHOLD), (f"ip:{ip}"[:160], IP_THRESHOLD)]

    @staticmethod
    def _is_locked(session: Session, keys: Sequence[tuple[str, int]], now: datetime) -> bool:
        rows = session.scalars(select(LoginThrottle).where(LoginThrottle.key.in_([k for k, _ in keys])))
        return any(row.locked_until is not None and row.locked_until > now for row in rows)

    @staticmethod
    def _register_failure(session: Session, keys: Sequence[tuple[str, int]], now: datetime) -> None:
        for key, threshold in keys:
            row = session.get(LoginThrottle, key)
            if row is None:
                row = LoginThrottle(key=key, failures=0, updated_at=now)
                session.add(row)
            if now - row.updated_at > THROTTLE_DECAY:
                row.failures, row.locked_until = 0, None
            row.failures += 1
            row.updated_at = now
            if row.failures >= threshold:
                seconds = min(MAX_LOCK_SECONDS, BASE_LOCK_SECONDS * 2 ** (row.failures - threshold))
                row.locked_until = now + timedelta(seconds=seconds)

    def throttled(self, key: str, threshold: int) -> bool:
        """Is a free-form throttle key (e.g. setup attempts from one address) currently locked?"""
        with self._factory() as session:
            return self._is_locked(session, [(key[:160], threshold)], self._clock())

    def register_failure(self, key: str, threshold: int) -> None:
        with self._factory() as session:
            self._register_failure(session, [(key[:160], threshold)], self._clock())
            session.commit()

    # ---- login / sessions -----------------------------------------------------------------------
    def login(self, username: str, password: str, *, ip: str, user_agent: str | None) -> LoginOutcome:
        now = self._clock()
        key = username_key(username)
        keys = self._keys(key, ip)
        password = password[: security.MAX_PASSWORD_LENGTH + 1]  # never feed argon2 an unbounded input
        with self._factory() as session:
            if self._is_locked(session, keys, now):
                security.dummy_verify(password)  # same cost, and attempts during a lock are not counted
                return LoginOutcome(False, None, "invalid")
            user = session.scalar(select(User).where(User.username_key == key))
            if user is not None and user.is_active:
                valid = security.verify_password(user.password_hash, password)
            else:
                valid = security.dummy_verify(password)
            if not valid or user is None:
                self._register_failure(session, keys, now)
                session.commit()
                return LoginOutcome(False, None, "invalid")
            session.execute(delete(LoginThrottle).where(LoginThrottle.key == keys[0][0]))
            if security.needs_rehash(user.password_hash):
                user.password_hash = security.hash_password(password)
            sid = security.generate_session_id()
            session.add(AuthSession(
                id_hash=security.hash_token(sid), user_id=user.id, csrf_token=secrets.token_urlsafe(32),
                created_at=now, last_seen_at=now, expires_at=now + ABSOLUTE_TIMEOUT,
                ip=ip[:64], user_agent=(user_agent or "")[:256] or None,
            ))
            session.commit()
            return LoginOutcome(True, sid)

    def resolve_session(self, session_id: str) -> SessionInfo | None:
        if not session_id or len(session_id) > 128:
            return None
        digest = security.hash_token(session_id)
        now = self._clock()
        with self._factory() as session:
            row = session.get(AuthSession, digest)
            if row is None:
                return None
            user = row.user
            if now >= row.expires_at or now - row.last_seen_at > IDLE_TIMEOUT or not user.is_active:
                session.delete(row)
                session.commit()
                return None
            if now - row.last_seen_at > TOUCH_INTERVAL:
                row.last_seen_at = now
                session.commit()
            return SessionInfo(user.id, user.username, user.role, row.csrf_token, digest, user.must_change_password)

    def logout(self, session_id: str) -> None:
        if not session_id or len(session_id) > 128:
            return
        with self._factory() as session:
            session.execute(delete(AuthSession).where(AuthSession.id_hash == security.hash_token(session_id)))
            session.commit()

    def revoke_user_sessions(self, user_id: str, *, keep: str | None = None) -> None:
        """End every session of a user (``keep``: a session id to leave alone)."""
        statement = delete(AuthSession).where(AuthSession.user_id == user_id)
        if keep:
            statement = statement.where(AuthSession.id_hash != security.hash_token(keep))
        with self._factory() as session:
            session.execute(statement)
            session.commit()

    def purge_expired(self) -> int:
        now = self._clock()
        with self._factory() as session:
            result = session.execute(delete(AuthSession).where(
                (AuthSession.expires_at <= now) | (AuthSession.last_seen_at < now - IDLE_TIMEOUT)
            ))
            session.commit()
            return result.rowcount

    # ---- password ---------------------------------------------------------------------------------
    def change_password(self, user_id: str, current: str, new: str, *, keep_session: str | None = None) -> None:
        with self._factory() as session:
            user = session.get(User, user_id)
            if user is None or not security.verify_password(user.password_hash, current):
                raise ValueError("현재 비밀번호가 올바르지 않습니다")
            security.validate_password(new, username=user.username)
            user.password_hash = security.hash_password(new)
            user.password_changed_at = self._clock()
            user.must_change_password = False
            statement = delete(AuthSession).where(AuthSession.user_id == user.id)
            if keep_session:
                statement = statement.where(AuthSession.id_hash != security.hash_token(keep_session))
            session.execute(statement)
            session.commit()

    # ---- stateless CSRF for the pre-login forms ---------------------------------------------------------
    def login_csrf_token(self) -> str:
        return self._csrf.dumps(secrets.token_urlsafe(8))

    def verify_login_csrf(self, token: str) -> bool:
        if not token or len(token) > 300:
            return False
        try:
            self._csrf.loads(token, max_age=LOGIN_CSRF_MAX_AGE)
        except BadSignature:
            return False
        return True
