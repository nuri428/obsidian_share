"""User administration against a real SQLite database (stage 5d)."""

import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import func, select

from obsidian_share.admin.auth import AuthService
from obsidian_share.admin.users import UserError, UserService
from obsidian_share.core.config import AppSettings
from obsidian_share.core.security import PasswordPolicyError, verify_password
from obsidian_share.db.migrate import upgrade
from obsidian_share.db.models import ApiToken, AuthSession, User, Vault
from obsidian_share.db.session import make_engine, make_session_factory

PW = "correct horse battery staple"
KEY = "Zq8vN2mXk4Rj7TcYw1BhLp9DsGf3AeUo5VtKiHn6"


@pytest.fixture
def factory(tmp_path: Path):
    url = f"sqlite:///{tmp_path / 'app.db'}"
    upgrade(url)
    engine = make_engine(url)
    yield make_session_factory(engine)
    engine.dispose()


@pytest.fixture
def users(factory) -> UserService:
    return UserService(factory)


@pytest.fixture
def auth(factory) -> AuthService:
    return AuthService(factory, AppSettings(_env_file=None, secret_key=KEY))


def make(users: UserService, name="alice", role="operator", password=PW) -> User:
    return users.create(name, role, password)


def one(factory, name: str) -> User:
    with factory() as s:
        return s.scalar(select(User).where(User.username_key == name.casefold()))


# --- create -------------------------------------------------------------------------------------
def test_create_hashes_the_password_and_requires_a_change_on_first_login(users, factory):
    user = make(users, "Alice")
    assert (user.username, user.username_key, user.role, user.is_active) == ("Alice", "alice", "operator", True)
    assert user.must_change_password is True, "an admin-chosen password is temporary"
    assert verify_password(user.password_hash, PW) and PW not in user.password_hash


def test_create_validates_everything(users):
    with pytest.raises(PasswordPolicyError):
        users.create("bob", "operator", "short")
    for bad_name in ["", "   ", "a b", "x" * 65, "<script>"]:
        with pytest.raises(ValueError):
            users.create(bad_name, "operator", PW)
    with pytest.raises(UserError):
        users.create("bob", "superuser", PW)
    assert users.list() == []


def test_usernames_are_unique_case_insensitively(users):
    make(users, "Alice")
    with pytest.raises(UserError, match="이미"):
        make(users, "ALICE")
    assert len(users.list()) == 1


# --- last administrator ------------------------------------------------------------------------------
def test_the_last_active_admin_can_be_neither_demoted_nor_deactivated_nor_deleted(users):
    only = make(users, "root", "admin")
    other = make(users, "ops", "operator")
    for action in (
        lambda: users.set_role(only.id, "operator", actor_id=other.id),
        lambda: users.set_active(only.id, False, actor_id=other.id),
        lambda: users.delete(only.id, actor_id=other.id),
    ):
        with pytest.raises(UserError, match="마지막 관리자"):
            action()
    assert users.get(only.id).role == "admin" and users.get(only.id).is_active


def test_with_a_second_active_admin_those_actions_are_allowed(users):
    first, second = make(users, "a1", "admin"), make(users, "a2", "admin")
    users.set_role(first.id, "operator", actor_id=second.id)
    assert users.get(first.id).role == "operator"
    with pytest.raises(UserError, match="마지막 관리자"):
        users.set_active(second.id, False, actor_id=first.id)


def test_an_inactive_admin_does_not_count_as_a_second_admin(users):
    first, second = make(users, "a1", "admin"), make(users, "a2", "admin")
    users.set_active(second.id, False, actor_id=first.id)
    helper = make(users, "ops", "operator")
    with pytest.raises(UserError, match="마지막 관리자"):
        users.set_role(first.id, "operator", actor_id=helper.id)


def _demote(service: UserService, barrier: threading.Barrier, outcomes: list[str], target: str, actor: str) -> None:
    barrier.wait()
    try:
        service.set_role(target, "operator", actor_id=actor)
        outcomes.append("ok")
    except UserError:
        outcomes.append("refused")


def test_two_admins_cannot_demote_each_other_at_the_same_time(factory):
    """The count check and the update are ONE statement, so the loser sees the winner's change."""
    for _ in range(15):
        with factory() as s:
            s.query(User).delete()
            s.commit()
        service = UserService(factory)
        a, b = service.create("a", "admin", PW), service.create("b", "admin", PW)
        outcomes: list[str] = []
        barrier = threading.Barrier(2)
        threads = [
            threading.Thread(target=_demote, args=(service, barrier, outcomes, a.id, b.id)),
            threading.Thread(target=_demote, args=(service, barrier, outcomes, b.id, a.id)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        with factory() as s:
            assert s.scalar(select(func.count()).select_from(User).where(User.role == "admin", User.is_active)) >= 1
        assert sorted(outcomes) == ["ok", "refused"]


def test_nobody_can_change_their_own_role_activity_or_existence(users):
    a, b = make(users, "a1", "admin"), make(users, "a2", "admin")
    for action in (
        lambda: users.set_role(a.id, "operator", actor_id=a.id),
        lambda: users.set_active(a.id, False, actor_id=a.id),
        lambda: users.delete(a.id, actor_id=a.id),
    ):
        with pytest.raises(UserError, match="본인"):
            action()
    assert b.id != a.id


# --- side effects -------------------------------------------------------------------------------------
def seed_session(factory, user: User) -> None:
    now = datetime.now(UTC)
    with factory() as s:
        s.add(AuthSession(id_hash=f"{user.id}".ljust(64, "x"), user_id=user.id, csrf_token="c", created_at=now, last_seen_at=now, expires_at=datetime(2099, 1, 1, tzinfo=UTC)))
        s.commit()


def sessions_of(factory, user: User) -> int:
    with factory() as s:
        return s.scalar(select(func.count()).select_from(AuthSession).where(AuthSession.user_id == user.id))


def test_role_change_deactivation_and_password_reset_end_the_users_sessions(users, factory):
    admin = make(users, "root", "admin")
    for action in (
        lambda u: users.set_role(u.id, "admin", actor_id=admin.id),
        lambda u: users.set_active(u.id, False, actor_id=admin.id),
        lambda u: users.reset_password(u.id, "another long passphrase!", actor_id=admin.id),
    ):
        user = make(users, f"user{id(action)}")
        seed_session(factory, user)
        assert sessions_of(factory, user) == 1
        action(user)
        assert sessions_of(factory, user) == 0


def test_a_no_op_role_change_keeps_the_sessions(users, factory):
    admin, user = make(users, "root", "admin"), make(users, "ops", "operator")
    seed_session(factory, user)
    users.set_role(user.id, "operator", actor_id=admin.id)
    assert sessions_of(factory, user) == 1


def test_reset_password_sets_the_new_password_and_forces_a_change(users, factory, auth):
    admin, user = make(users, "root", "admin"), make(users, "ops", "operator")
    with factory() as s:
        s.get(User, user.id).must_change_password = False
        s.commit()
    with pytest.raises(PasswordPolicyError):
        users.reset_password(user.id, "short", actor_id=admin.id)
    users.reset_password(user.id, "another long passphrase!", actor_id=admin.id)
    fresh = one(factory, "ops")
    assert fresh.must_change_password is True and verify_password(fresh.password_hash, "another long passphrase!")
    assert not auth.login("ops", PW, ip="198.51.100.7", user_agent=None).ok
    assert auth.login("ops", "another long passphrase!", ip="198.51.100.7", user_agent=None).ok


def test_a_deactivated_user_cannot_log_in_and_can_be_reactivated(users, auth):
    admin, user = make(users, "root", "admin"), make(users, "ops", "operator")
    users.set_active(user.id, False, actor_id=admin.id)
    assert not auth.login("ops", PW, ip="198.51.100.7", user_agent=None).ok
    users.set_active(user.id, True, actor_id=admin.id)
    assert auth.login("ops", PW, ip="198.51.100.7", user_agent=None).ok


def test_changing_the_password_clears_the_forced_change_flag(users, factory, auth):
    user = make(users, "ops", "operator")
    auth.change_password(user.id, PW, "another long passphrase!")
    assert one(factory, "ops").must_change_password is False


def test_delete_removes_sessions_and_tokens_but_not_vaults(users, factory):
    admin, user = make(users, "root", "admin"), make(users, "ops", "operator")
    seed_session(factory, user)
    with factory() as s:
        vault = Vault(slug="v", name="V", source_type="local", local_path="/x")
        s.add(vault)
        s.flush()
        s.add(ApiToken(name="t", user_id=user.id, token_hash="h" * 64, prefix="osk_aaaa", scopes=["read"], vaults=[vault]))
        s.commit()
    users.delete(user.id, actor_id=admin.id)
    with factory() as s:
        assert s.scalar(select(func.count()).select_from(ApiToken)) == 0 and s.scalar(select(func.count()).select_from(Vault)) == 1
        assert s.scalar(select(func.count()).select_from(AuthSession)) == 0


def test_unknown_users_are_reported(users):
    admin = make(users, "root", "admin")
    for action in (
        lambda: users.set_role("nope", "admin", actor_id=admin.id),
        lambda: users.set_active("nope", False, actor_id=admin.id),
        lambda: users.reset_password("nope", PW, actor_id=admin.id),
        lambda: users.delete("nope", actor_id=admin.id),
    ):
        with pytest.raises(UserError, match="찾을 수 없"):
            action()
