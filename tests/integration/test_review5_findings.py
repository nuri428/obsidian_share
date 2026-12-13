"""Regression tests for the independent stage-5 security review (findings 1-8)."""

import sqlite3
import threading

import pytest
from sqlalchemy import select

from obsidian_share.admin.auth import AuthService, username_key, validate_username
from obsidian_share.admin.tokens import TokenService
from obsidian_share.admin.users import UserService
from obsidian_share.core.config import AppSettings
from obsidian_share.db.migrate import upgrade
from obsidian_share.db.models import ApiToken, LoginThrottle, Vault
from obsidian_share.db.session import make_engine, make_session_factory
from tests.integration.test_admin_vaults import KEY, ORIGIN, PW, Console

IP = "198.51.100.9"


@pytest.fixture
def factory(tmp_path):
    url = f"sqlite:///{tmp_path / 'app.db'}"
    upgrade(url)
    engine = make_engine(url)
    yield make_session_factory(engine)
    engine.dispose()


@pytest.fixture
def auth(factory) -> AuthService:
    return AuthService(factory, AppSettings(_env_file=None, secret_key=KEY))


# 1 ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_setup_token_disables_setup(blank):
    settings = AppSettings(_env_file=None, secret_key=KEY, setup_token=blank)
    assert settings.setup_token is None, "a blank token must disable setup, never match a blank guess"


@pytest.mark.parametrize("tiny", ["short", "x" * 15])
def test_a_tiny_setup_token_is_refused_at_startup(tiny):
    with pytest.raises(ValueError, match="at least 16"):
        AppSettings(_env_file=None, secret_key=KEY, setup_token=tiny)


def test_a_sixteen_character_setup_token_is_accepted():
    assert AppSettings(_env_file=None, secret_key=KEY, setup_token="x" * 16).setup_token is not None


def test_setup_stays_closed_with_a_blank_token(tmp_path):
    from obsidian_share.admin.state import AdminState

    state = AdminState.create(AppSettings(_env_file=None, secret_key=KEY, data_dir=tmp_path, setup_token=""))
    assert state.setup_open() is False


# 2 ---------------------------------------------------------------------------------------------------
def test_the_temporary_password_cannot_be_kept_as_the_new_password(factory, auth):
    users = UserService(factory)
    user = users.create("alice", "operator", PW)
    with pytest.raises(ValueError, match="달라야"):
        auth.change_password(user.id, PW, PW)
    with factory() as s:
        from obsidian_share.db.models import User

        assert s.get(User, user.id).must_change_password is True


# 3 ---------------------------------------------------------------------------------------------------
def test_parallel_wrong_logins_are_all_counted(factory, auth):
    UserService(factory).create("admin", "admin", PW)
    barrier = threading.Barrier(24)

    def attempt() -> None:
        barrier.wait()
        auth.login("admin", "wrong password here", ip=IP, user_agent=None)

    threads = [threading.Thread(target=attempt) for _ in range(24)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    with factory() as s:
        counts = {r.key: r.failures for r in s.scalars(select(LoginThrottle))}
    counted = counts[f"ui:admin|{IP}"]
    assert counted >= 5 and counts[f"ip:{IP}"] >= 5
    # attempts that arrive once the lock is on are (by design) not counted, but none may be lost before it
    assert counted == counts[f"ip:{IP}"]


# 4 ---------------------------------------------------------------------------------------------------
def test_failed_logins_never_store_what_was_typed_in_the_username_box(tmp_path):
    con = Console(tmp_path)
    page = con.anon.get("/admin/login")
    secret = "my-real-password-123"
    res = con.anon.post("/admin/login", data={"csrf_token": con.token(page.text), "username": secret, "password": "x"}, headers={"Origin": ORIGIN})
    assert res.status_code == 401
    blob = " ".join(f"{a.actor} {a.target} {a.detail}" for a in con.audit())
    assert secret not in blob and "unknown" in blob
    assert secret not in con.admin.get("/admin/audit").text


def test_attempts_during_a_lock_do_not_flood_the_audit_log(tmp_path):
    con = Console(tmp_path)
    def fail() -> None:
        page = con.anon.get("/admin/login")
        con.anon.post("/admin/login", data={"csrf_token": con.token(page.text), "username": "root", "password": "wrong"}, headers={"Origin": ORIGIN})
    for _ in range(40):
        fail()
    failed = [a for a in con.audit() if a.action == "auth.login_failed"]
    assert 5 <= len(failed) <= 8, f"only the first few failures before the lock are recorded, got {len(failed)}"


# 5 ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("lookalike", ["ａdmin", "ADMIN", "Ａdmin"])
def test_compatibility_forms_collide_with_the_plain_name(lookalike):
    assert username_key(lookalike) == username_key("admin")


@pytest.mark.parametrize("mixed", ["аdmin", "adminο", "pаypal"])
def test_mixed_script_lookalike_names_are_refused(mixed):
    with pytest.raises(ValueError):
        validate_username(mixed)


@pytest.mark.parametrize("fine", ["김철수", "kim철수", "Алексей", "δοκιμή", "nuri.k-1@x"])
def test_legitimate_single_script_names_still_work(fine):
    assert validate_username(fine) == fine


def test_hangul_nfd_and_nfc_are_the_same_account():
    import unicodedata

    name = "한글사용자"
    assert username_key(unicodedata.normalize("NFD", name)) == username_key(name)


# 6 ---------------------------------------------------------------------------------------------------
def test_oversized_admin_requests_are_refused_before_parsing(tmp_path):
    con = Console(tmp_path)
    huge = "a" * (300 * 1024)
    res = con.anon.post("/admin/login", data={"csrf_token": "x", "username": "u", "password": huge}, headers={"Origin": ORIGIN})
    assert res.status_code == 413


def test_argon2_work_is_bounded_so_a_flood_cannot_exhaust_memory(factory, auth, monkeypatch):
    import obsidian_share.admin.auth as module

    assert module.MAX_PARALLEL_HASHES <= 8
    auth.set_hash_slots(1)
    started, release = threading.Event(), threading.Event()
    real = module.security.dummy_verify

    def slow(password: str) -> bool:
        started.set()
        release.wait(5)
        return real(password)

    monkeypatch.setattr(module.security, "dummy_verify", slow)
    first = threading.Thread(target=lambda: auth.login("nobody", "x" * 20, ip=IP, user_agent=None))
    first.start()
    assert started.wait(5)
    outcome = auth.login("nobody2", "x" * 20, ip="203.0.113.5", user_agent=None, wait_seconds=0.05)
    release.set()
    first.join(10)
    assert outcome.ok is False and outcome.reason == "busy"


# 7 ---------------------------------------------------------------------------------------------------
def test_a_password_reset_also_revokes_the_users_tokens(factory):
    users = UserService(factory)
    admin, ops = users.create("root", "admin", PW), users.create("ops", "operator", PW)
    with factory() as s:
        s.add(Vault(slug="main", name="Main", source_type="local", local_path="/a"))
        s.commit()
    tokens = TokenService(factory)
    plain, _ = tokens.create(ops.id, name="t", scopes=["read"], vault_slugs=["main"], expires_in_days=30)
    assert tokens.verify(plain)
    users.reset_password(ops.id, "another long passphrase!", actor_id=admin.id)
    assert tokens.verify(plain) is None
    with factory() as s:
        assert s.scalar(select(ApiToken.revoked_at)) is not None


def test_tokens_do_not_reach_disabled_vaults(factory):
    users = UserService(factory)
    admin = users.create("root", "admin", PW)
    with factory() as s:
        s.add_all([Vault(slug="on", name="On", source_type="local", local_path="/a"), Vault(slug="off", name="Off", source_type="local", local_path="/b")])
        s.commit()
    tokens = TokenService(factory)
    plain, _ = tokens.create(admin.id, name="t", scopes=["read"], vault_slugs=["on", "off"], expires_in_days=30)
    with factory() as s:
        s.scalar(select(Vault).where(Vault.slug == "off")).enabled = False
        s.commit()
    info = tokens.verify(plain)
    assert info.allows("on", "read") and not info.allows("off", "read")
    with factory() as s:
        s.scalar(select(Vault).where(Vault.slug == "on")).enabled = False
        s.commit()
    assert tokens.verify(plain) is None, "no enabled vault left in the range"


# 8 ---------------------------------------------------------------------------------------------------
def test_the_pre_migration_backup_contains_data_still_sitting_in_the_wal(tmp_path):
    db = tmp_path / "app.db"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE legacy (x TEXT)")
    conn.execute("INSERT INTO legacy VALUES ('only in the wal')")
    conn.commit()
    assert (tmp_path / "app.db-wal").stat().st_size > 0
    upgrade(f"sqlite:///{db}")  # connection stays open: the WAL is NOT checkpointed
    backup = next(tmp_path.glob("app.db.bak-*"))
    with sqlite3.connect(backup) as check:
        assert check.execute("SELECT x FROM legacy").fetchall() == [("only in the wal",)]
    conn.close()
