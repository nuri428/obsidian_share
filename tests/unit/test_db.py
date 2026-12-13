"""SQLite models, migrations and constraints (stage 5a)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.exc import IntegrityError

from obsidian_share.db.migrate import current_revision, head_revision, upgrade
from obsidian_share.db.models import (
    ApiToken,
    AuditLog,
    AuthSession,
    Base,
    LoginThrottle,
    SiteSettingsRow,
    User,
    Vault,
)
from obsidian_share.db.session import make_engine, make_session_factory


@pytest.fixture
def db_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'app.db'}"


@pytest.fixture
def session(db_url):
    upgrade(db_url)
    engine = make_engine(db_url)
    factory = make_session_factory(engine)
    with factory() as s:
        yield s
    engine.dispose()


def user(name: str = "nuri", role: str = "admin") -> User:
    return User(username=name, username_key=name.casefold(), password_hash="x", role=role)


def vault(slug: str = "main") -> Vault:
    return Vault(slug=slug, name=slug.title(), source_type="local", local_path="/vaults/main")


# --- migrations ------------------------------------------------------------------------------
def test_upgrade_creates_every_table_and_is_idempotent(db_url):
    upgrade(db_url)
    upgrade(db_url)
    names = set(inspect(create_engine(db_url)).get_table_names())
    expected = {t.name for t in Base.metadata.sorted_tables} | {"alembic_version"}
    assert names == expected
    assert current_revision(db_url) == head_revision()


def test_the_migration_matches_the_models_exactly(db_url):
    """Guards against editing a model without writing a migration."""
    upgrade(db_url)
    engine = create_engine(db_url)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == [], diff


def test_a_backup_is_taken_before_migrating_an_existing_database(tmp_path):
    """A database file that exists but is not at the head revision is copied first."""
    import sqlite3

    db = tmp_path / "app.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE legacy (x TEXT)")
        conn.execute("INSERT INTO legacy VALUES ('keep me')")
    upgrade(f"sqlite:///{db}")
    backups = list(tmp_path.glob("app.db.bak-*"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as conn:
        assert conn.execute("SELECT x FROM legacy").fetchall() == [("keep me",)]
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "users" not in tables, "the backup is the pre-migration state"


def test_no_backup_for_a_fresh_or_current_database(tmp_path):
    url = f"sqlite:///{tmp_path / 'app.db'}"
    upgrade(url)
    upgrade(url)
    assert list(tmp_path.glob("app.db.bak-*")) == []


def test_in_memory_databases_can_be_migrated():
    upgrade("sqlite://")  # must not try to back up a file


# --- engine behaviour --------------------------------------------------------------------------
def test_sqlite_pragmas_are_set(db_url):
    engine = make_engine(db_url)
    with engine.connect() as conn:
        assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1
        assert conn.execute(text("PRAGMA journal_mode")).scalar().lower() == "wal"
        assert conn.execute(text("PRAGMA busy_timeout")).scalar() >= 5000
    engine.dispose()


def test_datetimes_roundtrip_as_timezone_aware_utc(session):
    when = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    session.add(AuditLog(at=when, actor="a", action="x"))
    session.commit()
    stored = session.scalar(select(AuditLog.at))
    assert stored == when and stored.tzinfo is not None and stored.utcoffset() == timedelta(0)


# --- users / sessions -----------------------------------------------------------------------------
def test_usernames_are_unique_case_insensitively(session):
    session.add(user("Nuri"))
    session.commit()
    session.add(user("NURI"))
    with pytest.raises(IntegrityError):
        session.commit()


def test_role_is_constrained(session):
    session.add(user("x", role="superuser"))
    with pytest.raises(IntegrityError):
        session.commit()


def test_deleting_a_user_removes_sessions_and_tokens(session):
    u = user()
    v = vault()
    session.add_all([u, v])
    session.flush()
    now = datetime.now(UTC)
    session.add(AuthSession(id_hash="h" * 64, user_id=u.id, csrf_token="c", created_at=now, last_seen_at=now, expires_at=now + timedelta(hours=1)))
    token = ApiToken(name="t", user_id=u.id, token_hash="t" * 64, prefix="osk_abcd", scopes=["read"], vaults=[v])
    session.add(token)
    session.commit()
    session.delete(u)
    session.commit()
    assert session.scalar(select(AuthSession)) is None and session.scalar(select(ApiToken)) is None
    assert session.scalar(select(Vault)) is not None


# --- vaults / tokens ---------------------------------------------------------------------------------
def test_slugs_are_unique(session):
    session.add_all([vault("a"), vault("a")])
    with pytest.raises(IntegrityError):
        session.commit()


def test_vault_defaults_are_the_safe_ones(session):
    v = vault()
    session.add(v)
    session.commit()
    assert v.enabled is True and v.default_policy == "opt_in" and v.sync_owner == "server"
    assert v.public_tags == ["public", "publish"] and v.private_tags == ["private", "draft"]
    assert ".obsidian/**" in v.exclude_globs and v.include_globs == [] and v.credential_enc is None
    assert len(v.id) == 32


def test_source_type_and_policy_are_constrained(session):
    bad = vault()
    bad.source_type = "ftp"
    session.add(bad)
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()
    bad = vault("b")
    bad.default_policy = "everything"
    session.add(bad)
    with pytest.raises(IntegrityError):
        session.commit()


def test_a_token_is_scoped_to_an_explicit_vault_list_and_follows_vault_deletion(session):
    u, v1, v2 = user(), vault("one"), vault("two")
    session.add_all([u, v1, v2])
    session.flush()
    token = ApiToken(name="agent", user_id=u.id, token_hash="a" * 64, prefix="osk_1234", scopes=["read", "write"], vaults=[v1, v2])
    session.add(token)
    session.commit()
    assert {v.slug for v in token.vaults} == {"one", "two"}
    session.delete(v1)
    session.commit()
    session.refresh(token)
    assert {v.slug for v in token.vaults} == {"two"}, "deleting a vault must shrink every token's range"


def test_token_hashes_are_unique(session):
    u = user()
    session.add(u)
    session.flush()
    session.add_all([
        ApiToken(name="a", user_id=u.id, token_hash="h" * 64, prefix="osk_aaaa", scopes=["read"]),
        ApiToken(name="b", user_id=u.id, token_hash="h" * 64, prefix="osk_bbbb", scopes=["read"]),
    ])
    with pytest.raises(IntegrityError):
        session.commit()


# --- singleton settings / throttle / audit ------------------------------------------------------------
def test_site_settings_is_a_singleton_row(session):
    session.add(SiteSettingsRow(id=1))
    session.commit()
    row = session.get(SiteSettingsRow, 1)
    assert row.preset == "obsidian" and row.default_mode == "system" and row.multi_vault is False
    session.add(SiteSettingsRow(id=2))
    with pytest.raises(IntegrityError):
        session.commit()


def test_login_throttle_rows_are_keyed(session):
    session.add(LoginThrottle(key="u:nuri", failures=3))
    session.commit()
    session.add(LoginThrottle(key="u:nuri", failures=1))
    with pytest.raises(IntegrityError):
        session.commit()


def test_audit_log_is_append_only_by_convention_and_stores_json(session):
    session.add(AuditLog(actor="admin", action="vault.update", target="main", detail={"fields": ["name"]}, ip="203.0.113.7"))
    session.commit()
    row = session.scalar(select(AuditLog))
    assert row.detail == {"fields": ["name"]} and row.id == 1 and row.at is not None
