"""API tokens: creation, listing, revocation and verification (stage 5d; used by MCP in stage 6)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from obsidian_share.admin.tokens import MAX_TOKENS_PER_USER, TokenError, TokenService
from obsidian_share.admin.users import UserService
from obsidian_share.core.security import hash_token
from obsidian_share.db.migrate import upgrade
from obsidian_share.db.models import ApiToken, Vault
from obsidian_share.db.session import make_engine, make_session_factory

PW = "correct horse battery staple"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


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
def world(factory):
    users = UserService(factory)
    admin, ops = users.create("root", "admin", PW), users.create("ops", "operator", PW)
    with factory() as s:
        s.add_all([Vault(slug="main", name="Main", source_type="local", local_path="/a"), Vault(slug="work", name="Work", source_type="local", local_path="/b")])
        s.commit()
    return users, admin, ops


@pytest.fixture
def tokens(factory, clock) -> TokenService:
    return TokenService(factory, clock=clock)


def create(tokens, owner, **kw):
    args = {"name": "agent", "scopes": ["read"], "vault_slugs": ["main"], "expires_in_days": 90}
    return tokens.create(owner.id, **{**args, **kw})


# --- create ---------------------------------------------------------------------------------------
def test_create_returns_the_plaintext_once_and_stores_only_a_hash(tokens, world, factory):
    _, admin, _ = world
    plain, view = create(tokens, admin, scopes=["read", "write"], vault_slugs=["main", "work"])
    assert plain.startswith("osk_") and len(plain) >= 40
    with factory() as s:
        row = s.scalar(select(ApiToken))
        slugs = {v.slug for v in row.vaults}
    assert row.token_hash == hash_token(plain) and plain not in (row.token_hash, row.prefix, row.name)
    assert row.prefix == plain[:8] and set(row.scopes) == {"read", "write"} and slugs == {"main", "work"}
    assert view.prefix == row.prefix and not hasattr(view, "token_hash") and plain not in repr(view)


def test_expiry_is_set_from_days_and_can_be_unlimited(tokens, world, clock, factory):
    _, admin, _ = world
    create(tokens, admin, expires_in_days=30)
    create(tokens, admin, name="forever", expires_in_days=None)
    with factory() as s:
        rows = {r.name: r for r in s.scalars(select(ApiToken))}
    assert rows["agent"].expires_at == clock.now + timedelta(days=30) and rows["forever"].expires_at is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": ""}, {"name": "x" * 101}, {"name": "a\x00b"}, {"scopes": []}, {"scopes": ["admin"]}, {"scopes": ["read", "root"]},
        {"vault_slugs": []}, {"vault_slugs": ["nope"]}, {"vault_slugs": ["main", "nope"]}, {"expires_in_days": 0}, {"expires_in_days": -5}, {"expires_in_days": 4000},
    ],
)
def test_invalid_token_requests_are_refused_and_create_nothing(tokens, world, factory, overrides):
    _, admin, _ = world
    with pytest.raises(TokenError):
        create(tokens, admin, **overrides)
    with factory() as s:
        assert s.scalar(select(ApiToken)) is None


def test_write_implies_read_is_not_assumed(tokens, world):
    _, admin, _ = world
    _, view = create(tokens, admin, scopes=["write"])
    assert view.scopes == ("write",)


def test_the_number_of_tokens_per_user_is_bounded(tokens, world):
    _, _, ops = world
    for i in range(MAX_TOKENS_PER_USER):
        create(tokens, ops, name=f"t{i}")
    with pytest.raises(TokenError, match="최대"):
        create(tokens, ops, name="one too many")
    other = world[1]
    create(tokens, other, name="another users budget is separate")


def test_revoked_and_expired_tokens_do_not_count_against_the_limit(tokens, world, clock):
    _, _, ops = world
    for i in range(MAX_TOKENS_PER_USER):
        create(tokens, ops, name=f"t{i}", expires_in_days=1)
    clock.now += timedelta(days=2)
    create(tokens, ops, name="fits now")


# --- list / revoke ------------------------------------------------------------------------------------
def test_listing_shows_owner_vaults_and_status_but_never_a_secret(tokens, world, clock):
    _, admin, ops = world
    create(tokens, admin, name="a", vault_slugs=["main", "work"])
    create(tokens, ops, name="b", expires_in_days=1)
    clock.now += timedelta(days=2)
    everyone = {v.name: v for v in tokens.list_tokens(None)}
    assert set(everyone) == {"a", "b"} and everyone["a"].owner == "root" and everyone["a"].vaults == ("main", "work")
    assert everyone["a"].status == "active" and everyone["b"].status == "expired"
    assert [v.name for v in tokens.list_tokens(ops.id)] == ["b"]


def test_revoke_rules(tokens, world):
    _, admin, ops = world
    _, mine = create(tokens, ops, name="mine")
    _, theirs = create(tokens, admin, name="theirs")
    assert tokens.revoke(theirs.id, by_user_id=ops.id, is_admin=False) is False, "an operator cannot revoke someone else's token"
    assert tokens.revoke(mine.id, by_user_id=ops.id, is_admin=False) is True
    assert tokens.revoke(theirs.id, by_user_id=admin.id, is_admin=True) is True
    assert tokens.revoke(mine.id, by_user_id=admin.id, is_admin=True) is True, "idempotent"
    assert tokens.revoke("nope", by_user_id=admin.id, is_admin=True) is False
    assert {v.status for v in tokens.list_tokens(None)} == {"revoked"}


# --- verify (what MCP will call on every request) --------------------------------------------------------
def test_a_valid_token_verifies_with_its_exact_range(tokens, world):
    _, admin, _ = world
    plain, _ = create(tokens, admin, scopes=["read", "write"], vault_slugs=["main"])
    info = tokens.verify(plain)
    assert info is not None and info.owner == "root" and info.scopes == frozenset({"read", "write"})
    assert info.allows("main", "read") and info.allows("main", "write")
    assert not info.allows("work", "read"), "outside the vault range"
    assert not info.allows("main", "delete")


def test_a_read_token_cannot_write(tokens, world):
    _, admin, _ = world
    info = tokens.verify(create(tokens, admin, scopes=["read"])[0])
    assert info.allows("main", "read") and not info.allows("main", "write")


@pytest.mark.parametrize("bad", ["", "osk_", "osk_nope", "x" * 300, "Bearer abc", "osk_" + "a" * 43, "../../etc/passwd", "osk_\x00"])
def test_garbage_and_unknown_tokens_never_verify(tokens, world, bad):
    create(tokens, world[1])
    assert tokens.verify(bad) is None


def test_the_hash_is_not_a_credential(tokens, world, factory):
    _, admin, _ = world
    create(tokens, admin)
    with factory() as s:
        stored = s.scalar(select(ApiToken.token_hash))
    assert tokens.verify(stored) is None, "knowing the database must not be enough to authenticate"


def test_revoked_expired_and_orphaned_tokens_stop_working(tokens, world, clock, factory):
    users, admin, ops = world
    plain, view = create(tokens, ops, expires_in_days=10)
    assert tokens.verify(plain)
    tokens.revoke(view.id, by_user_id=admin.id, is_admin=True)
    assert tokens.verify(plain) is None

    plain2, _ = create(tokens, ops, name="two", expires_in_days=1)
    clock.now += timedelta(days=1, seconds=1)
    assert tokens.verify(plain2) is None

    plain3, _ = create(tokens, ops, name="three")
    assert tokens.verify(plain3)
    users.set_active(ops.id, False, actor_id=admin.id)
    assert tokens.verify(plain3) is None, "deactivating the owner disables their tokens at once"
    users.set_active(ops.id, True, actor_id=admin.id)
    assert tokens.verify(plain3)

    with factory() as s:
        s.query(Vault).delete()
        s.commit()
    assert tokens.verify(plain3) is None, "a token whose every vault was deleted has no range left"


def test_deleting_one_vault_shrinks_the_range_of_existing_tokens(tokens, world, factory):
    _, admin, _ = world
    plain, _ = create(tokens, admin, vault_slugs=["main", "work"])
    with factory() as s:
        s.delete(s.scalar(select(Vault).where(Vault.slug == "work")))
        s.commit()
    info = tokens.verify(plain)
    assert info.allows("main", "read") and not info.allows("work", "read")


def test_last_used_is_recorded_but_not_on_every_request(tokens, world, clock, factory):
    _, admin, _ = world
    plain, _ = create(tokens, admin)
    tokens.verify(plain)
    with factory() as s:
        first = s.scalar(select(ApiToken.last_used_at))
    assert first == clock.now
    clock.now += timedelta(seconds=10)
    tokens.verify(plain)
    with factory() as s:
        assert s.scalar(select(ApiToken.last_used_at)) == first, "writes are throttled to once a minute"
    clock.now += timedelta(minutes=2)
    tokens.verify(plain)
    with factory() as s:
        assert s.scalar(select(ApiToken.last_used_at)) == clock.now


def test_two_users_never_share_token_material(tokens, world):
    _, admin, ops = world
    a, _ = create(tokens, admin)
    b, _ = create(tokens, ops)
    assert a != b and tokens.verify(a).owner == "root" and tokens.verify(b).owner == "ops"


def test_only_administrators_can_issue_write_tokens(tokens, world):
    _, admin, ops = world
    with pytest.raises(TokenError, match="관리자"):
        create(tokens, ops, scopes=["read", "write"])
    with pytest.raises(TokenError, match="관리자"):
        create(tokens, ops, scopes=["write"])
    create(tokens, ops, scopes=["read"])
    create(tokens, admin, name="admin write", scopes=["read", "write"])


def test_a_token_expires_exactly_at_its_expiry_instant(tokens, world, clock):
    _, admin, _ = world
    plain, _ = create(tokens, admin, expires_in_days=1)
    clock.now += timedelta(days=1) - timedelta(microseconds=1)
    assert tokens.verify(plain) is not None, "one microsecond before expiry it still works"
    clock.now += timedelta(microseconds=1)
    assert tokens.verify(plain) is None, "AT the expiry instant it is already expired"
    assert [v.status for v in tokens.list_tokens(None)] == ["expired"]
