"""AuthService against a real SQLite database (stage 5b)."""

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select

from obsidian_share.admin.auth import AuthService, LoginOutcome
from obsidian_share.core import security
from obsidian_share.core.config import AppSettings
from obsidian_share.core.security import PasswordPolicyError, hash_password
from obsidian_share.db.migrate import upgrade
from obsidian_share.db.models import AuthSession, LoginThrottle, User
from obsidian_share.db.session import make_engine, make_session_factory

PW = "correct horse battery staple"
KEY = "Zq8vN2mXk4Rj7TcYw1BhLp9DsGf3AeUo5VtKiHn6"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw) -> None:
        self.now += timedelta(**kw)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def factory(tmp_path: Path):
    url = f"sqlite:///{tmp_path / 'app.db'}"
    upgrade(url)
    engine = make_engine(url)
    yield make_session_factory(engine)
    engine.dispose()


@pytest.fixture
def auth(factory, clock) -> AuthService:
    settings = AppSettings(_env_file=None, secret_key=KEY)
    service = AuthService(factory, settings, clock=clock)
    assert service.create_first_admin("Nuri", PW) is not None
    return service


def count(factory, model) -> int:
    with factory() as s:
        return s.scalar(select(func.count()).select_from(model))


def login(auth: AuthService, username="nuri", password=PW, ip="198.51.100.7") -> LoginOutcome:
    return auth.login(username, password, ip=ip, user_agent="pytest")


# --- first admin ------------------------------------------------------------------------------
def test_first_admin_is_created_once(factory, clock):
    service = AuthService(factory, AppSettings(_env_file=None, secret_key=KEY), clock=clock)
    assert service.has_users() is False
    created = service.create_first_admin("Nuri", PW)
    assert created is not None and created.role == "admin" and created.username == "Nuri"
    assert created.username_key == "nuri" and created.password_hash.startswith("$argon2id$")
    assert service.has_users() is True
    assert service.create_first_admin("Someone", PW) is None, "setup must be impossible once a user exists"
    assert count(factory, User) == 1


def test_concurrent_setups_create_exactly_one_admin(factory, clock):
    service = AuthService(factory, AppSettings(_env_file=None, secret_key=KEY), clock=clock)
    results: list[object] = []
    barrier = threading.Barrier(8)

    def attempt(i: int) -> None:
        barrier.wait()
        results.append(service.create_first_admin(f"admin{i}", PW))

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sum(r is not None for r in results) == 1
    assert count(factory, User) == 1


def test_first_admin_password_policy_and_username_rules(factory, clock):
    service = AuthService(factory, AppSettings(_env_file=None, secret_key=KEY), clock=clock)
    with pytest.raises(PasswordPolicyError):
        service.create_first_admin("nuri", "short")
    for bad in ["", "   ", "a" * 65, "with space", "semi;colon", "<script>"]:
        with pytest.raises(ValueError):
            service.create_first_admin(bad, PW)
    assert service.has_users() is False


# --- login / sessions --------------------------------------------------------------------------
def test_login_creates_a_session_and_stores_only_its_hash(auth, factory):
    outcome = login(auth)
    assert outcome.ok and outcome.session_id and outcome.reason is None
    with factory() as s:
        row = s.scalar(select(AuthSession))
    assert row.id_hash == security.hash_token(outcome.session_id) and outcome.session_id not in (row.id_hash, row.csrf_token)
    info = auth.resolve_session(outcome.session_id)
    assert info.username == "Nuri" and info.role == "admin" and info.csrf_token == row.csrf_token and len(info.csrf_token) >= 32


def test_every_login_gets_a_fresh_session_id(auth):
    assert login(auth).session_id != login(auth).session_id


@pytest.mark.parametrize("name", ["nuri", "NURI", "  Nuri  "])
def test_usernames_are_case_insensitive_and_trimmed(auth, name):
    assert login(auth, username=name).ok


def test_wrong_password_unknown_user_and_inactive_user_look_identical(auth, factory):
    with factory() as s:
        s.add(User(username="sleepy", username_key="sleepy", password_hash=hash_password(PW), role="operator", is_active=False))
        s.commit()
    outcomes = [login(auth, password="wrong password entirely"), login(auth, username="ghost"), login(auth, username="sleepy")]
    assert all(not o.ok and o.reason == "invalid" and o.session_id is None for o in outcomes)
    assert count(factory, AuthSession) == 0


def test_login_upgrades_an_outdated_hash(auth, factory):
    from argon2 import PasswordHasher

    weak = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash(PW)
    with factory() as s:
        s.scalar(select(User)).password_hash = weak
        s.commit()
    assert login(auth).ok
    with factory() as s:
        upgraded = s.scalar(select(User)).password_hash
    assert upgraded != weak and security.needs_rehash(upgraded) is False


def test_logout_removes_the_session(auth):
    sid = login(auth).session_id
    auth.logout(sid)
    assert auth.resolve_session(sid) is None
    auth.logout(sid)  # idempotent
    auth.logout("not-a-session")


@pytest.mark.parametrize("sid", ["", "x", "a" * 500, "../../etc/passwd", "'; DROP TABLE users;--"])
def test_garbage_session_ids_resolve_to_nothing(auth, sid):
    assert auth.resolve_session(sid) is None


def test_sessions_expire_when_idle_and_after_the_absolute_limit(auth, clock, factory):
    sid = login(auth).session_id
    for _ in range(6):  # steady activity every ~2 hours keeps the idle timer fresh...
        clock.advance(hours=1, minutes=59)
        assert auth.resolve_session(sid) is not None
    clock.advance(minutes=10)  # ...but 12 hours after login the session ends regardless
    assert auth.resolve_session(sid) is None
    assert count(factory, AuthSession) == 0, "expired sessions are deleted"
    idle = login(auth).session_id
    clock.advance(hours=2, minutes=1)
    assert auth.resolve_session(idle) is None


def test_deactivating_a_user_kills_their_sessions(auth, factory):
    sid = login(auth).session_id
    with factory() as s:
        s.scalar(select(User)).is_active = False
        s.commit()
    assert auth.resolve_session(sid) is None


def test_expired_sessions_can_be_purged(auth, clock, factory):
    login(auth)
    login(auth)
    clock.advance(days=2)
    assert auth.purge_expired() == 2 and count(factory, AuthSession) == 0


# --- throttling ---------------------------------------------------------------------------------
def fail(auth, n, **kw):
    for _ in range(n):
        assert not login(auth, password="wrong password entirely", **kw).ok


def test_five_failures_lock_that_user_from_that_ip_even_for_the_right_password(auth):
    fail(auth, 5)
    locked = login(auth)
    assert not locked.ok and locked.reason == "invalid"


def test_the_lock_is_per_ip_so_an_attacker_cannot_lock_the_admin_out_everywhere(auth):
    fail(auth, 8, ip="203.0.113.66")
    assert login(auth, ip="198.51.100.7").ok, "the real admin, from another address, still gets in"


def test_the_lock_expires_and_backs_off_exponentially(auth, clock):
    fail(auth, 5)  # lock for 30 s
    clock.advance(seconds=29)
    assert not login(auth).ok, "still locked; attempts during a lock are not counted against the user"
    clock.advance(seconds=2)
    fail(auth, 1)  # the 6th failure doubles the lock to 60 s
    clock.advance(seconds=40)
    assert not login(auth).ok
    clock.advance(seconds=21)
    assert login(auth).ok


def test_lock_duration_is_capped(auth, clock):
    for _ in range(40):
        login(auth, password="wrong password entirely")
        clock.advance(seconds=901)
    fail(auth, 1)
    clock.advance(seconds=901)
    assert login(auth).ok


def test_a_successful_login_resets_the_counter(auth):
    fail(auth, 4)
    assert login(auth).ok
    fail(auth, 4)
    assert login(auth).ok, "4 + success + 4 never reaches the threshold of 5"


def test_unknown_usernames_are_counted_like_real_ones(auth, factory):
    fail(auth, 5, username="ghost")
    with factory() as s:
        keys = {r.key for r in s.scalars(select(LoginThrottle))}
    assert any(k.startswith("ui:ghost|") for k in keys)
    assert not login(auth, username="ghost", password=PW).ok


def test_one_ip_spraying_many_usernames_is_locked_as_a_whole(auth):
    for i in range(30):
        login(auth, username=f"user{i}", password="wrong password entirely", ip="203.0.113.99")
    assert not login(auth, ip="203.0.113.99").ok
    assert login(auth, ip="198.51.100.7").ok


def test_failure_counters_decay_after_a_day(auth, clock):
    fail(auth, 4)
    clock.advance(days=1, minutes=1)
    fail(auth, 4)
    assert login(auth).ok


def test_throttle_keys_are_bounded_for_hostile_input(auth, factory):
    login(auth, username="x" * 5000, password="whatever whatever")
    with factory() as s:
        assert all(len(r.key) <= 160 for r in s.scalars(select(LoginThrottle)))


# --- password change --------------------------------------------------------------------------------
def test_change_password_requires_the_current_one_and_keeps_only_the_current_session(auth):
    keep, other = login(auth).session_id, login(auth).session_id
    with pytest.raises(ValueError):
        auth.change_password(auth.resolve_session(keep).user_id, "not my password at all", "another long passphrase!")
    with pytest.raises(PasswordPolicyError):
        auth.change_password(auth.resolve_session(keep).user_id, PW, "short")
    auth.change_password(auth.resolve_session(keep).user_id, PW, "another long passphrase!", keep_session=keep)
    assert auth.resolve_session(keep) is not None and auth.resolve_session(other) is None
    assert not login(auth).ok
    assert login(auth, password="another long passphrase!").ok


def test_revoke_user_sessions(auth):
    a, b = login(auth).session_id, login(auth).session_id
    uid = auth.resolve_session(a).user_id
    auth.revoke_user_sessions(uid)
    assert auth.resolve_session(a) is None and auth.resolve_session(b) is None


# --- stateless login CSRF -----------------------------------------------------------------------------
def test_login_csrf_tokens_are_signed_and_expire(auth, clock):
    token = auth.login_csrf_token()
    assert auth.verify_login_csrf(token) is True
    assert auth.verify_login_csrf(token + "x") is False
    assert auth.verify_login_csrf("") is False and auth.verify_login_csrf("garbage") is False
    other = AuthService(auth._factory, AppSettings(_env_file=None, secret_key="Different" + KEY), clock=clock)
    assert other.verify_login_csrf(token) is False, "tokens are bound to this server's secret"
    clock.advance(hours=2)
    assert auth.verify_login_csrf(token) is False
