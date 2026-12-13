"""Users, API tokens, audit log and account actions over HTTP (stage 5d)."""

import re

import pytest
from sqlalchemy import select

from obsidian_share.db.models import ApiToken, AuditLog, AuthSession, User
from tests.integration.test_admin_vaults import ORIGIN, PW, Console

NEW_PW = "another long passphrase!"


@pytest.fixture
def con(tmp_path) -> Console:
    return Console(tmp_path)


def uid(con: Console, name: str) -> str:
    with con.state.sessions() as s:
        return s.scalar(select(User.id).where(User.username_key == name))


def create_user(con: Console, name="alice", role="operator", password=PW):
    return con.post(con.admin, "/admin/users", {"username": name, "role": role, "password": password})


def login_as(con: Console, name: str, password: str):
    client = con.client()
    page = client.get("/admin/login")
    res = client.post("/admin/login", data={"csrf_token": con.token(page.text), "username": name, "password": password}, headers={"Origin": ORIGIN})
    return client, res


def audit_actions(con: Console) -> list[str]:
    return [a.action for a in con.audit()]


# --- access ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["/admin/users", "/admin/audit"])
def test_users_and_audit_are_admin_only(con, path):
    assert con.anon.get(path).status_code == 303
    assert con.operator().get(path).status_code == 403
    assert con.admin.get(path).status_code == 200


def test_operators_get_the_token_page_but_not_the_admin_menu_entries(con):
    page = con.operator().get("/admin/tokens")
    assert page.status_code == 200
    assert 'href="/admin/users"' not in page.text and 'href="/admin/audit"' not in page.text
    assert 'href="/admin/users"' in con.admin.get("/admin/").text


USER_POSTS = [
    ("/admin/users", {"username": "x", "role": "operator", "password": PW}),
    ("/admin/users/{id}/role", {"role": "admin"}),
    ("/admin/users/{id}/active", {"active": "0"}),
    ("/admin/users/{id}/password", {"password": NEW_PW}),
    ("/admin/users/{id}/delete", {"confirm_username": "ops"}),
]


@pytest.mark.parametrize("path,data", USER_POSTS)
def test_user_actions_are_admin_only_and_csrf_protected(con, path, data):
    ops = con.operator()
    target = uid(con, "ops")
    url = path.format(id=target)
    assert con.post(ops, url, data).status_code == 403
    assert con.post(con.admin, url, data, csrf=False).status_code == 403
    assert con.post(con.admin, url, data, origin="https://evil.example.com").status_code == 403
    assert con.admin.post(url, data={**data, "csrf_token": "forged"}, headers={"Origin": ORIGIN}).status_code == 403
    assert uid(con, "ops") == target, "nothing was deleted by the refused requests"


# --- user lifecycle -----------------------------------------------------------------------------------
def test_an_admin_created_account_must_change_its_password_before_anything_else(con):
    assert create_user(con, "alice").status_code == 303
    alice, res = login_as(con, "alice", PW)
    assert res.status_code == 303
    for path in ("/admin/", "/admin/vaults", "/admin/tokens", "/admin/theme"):
        moved = alice.get(path)
        assert moved.status_code == 303 and moved.headers["location"] == "/admin/account?must=1", path
    account = alice.get("/admin/account?must=1")
    assert account.status_code == 200 and "임시 비밀번호" in account.text
    assert con.post(alice, "/admin/account/password", {"current": PW, "new": NEW_PW, "confirm": NEW_PW}).status_code == 303
    assert alice.get("/admin/").status_code == 200 and alice.get("/admin/tokens").status_code == 200


def test_a_user_who_must_change_the_password_can_still_log_out(con):
    create_user(con, "alice")
    alice, _ = login_as(con, "alice", PW)
    assert alice.get("/admin/").status_code == 303
    token = con.token(alice.get("/admin/account").text)
    res = alice.post("/admin/logout", data={"csrf_token": token}, headers={"Origin": ORIGIN})
    assert res.status_code == 303 and res.headers["location"] == "/admin/login"


@pytest.mark.parametrize("overrides,needle", [({"username": "a b"}, "사용자명"), ({"password": "short"}, "12자"), ({"role": "root"}, "역할")])
def test_invalid_user_input_is_refused(con, overrides, needle):
    res = create_user(con, **{"name": "bob", **{("name" if k == "username" else k): v for k, v in overrides.items()}})
    assert res.status_code == 400 and needle in res.text
    assert uid(con, "bob") is None


def test_duplicate_usernames_are_refused(con):
    create_user(con, "alice")
    assert create_user(con, "ALICE").status_code == 400


def test_changing_a_role_logs_the_user_out_everywhere(con):
    ops = con.operator()
    assert ops.get("/admin/vaults").status_code == 200
    res = con.post(con.admin, f"/admin/users/{uid(con, 'ops')}/role", {"role": "admin"})
    assert res.status_code == 303
    assert ops.get("/admin/vaults").status_code == 303, "the old session died with the role change"
    again, ok = login_as(con, "ops", PW)
    assert ok.status_code == 303 and again.get("/admin/users").status_code == 200
    assert "user.role_changed" in audit_actions(con)


def test_deactivating_a_user_ends_their_session_and_blocks_login(con):
    ops = con.operator()
    con.post(con.admin, f"/admin/users/{uid(con, 'ops')}/active", {"active": "0"})
    assert ops.get("/admin/").status_code == 303
    _, res = login_as(con, "ops", PW)
    assert res.status_code == 401
    con.post(con.admin, f"/admin/users/{uid(con, 'ops')}/active", {"active": "1"})
    assert login_as(con, "ops", PW)[1].status_code == 303


def test_resetting_a_password_forces_a_change_and_ends_sessions(con):
    ops = con.operator()
    con.post(con.admin, f"/admin/users/{uid(con, 'ops')}/password", {"password": NEW_PW})
    assert ops.get("/admin/").status_code == 303
    assert login_as(con, "ops", PW)[1].status_code == 401
    fresh, res = login_as(con, "ops", NEW_PW)
    assert res.status_code == 303 and fresh.get("/admin/").headers["location"] == "/admin/account?must=1"


def test_weak_reset_passwords_are_refused(con):
    con.operator()
    res = con.post(con.admin, f"/admin/users/{uid(con, 'ops')}/password", {"password": "short"})
    assert res.status_code == 400 and login_as(con, "ops", PW)[1].status_code == 303


def test_you_cannot_change_yourself_and_admins_can_manage_each_other(con):
    root = uid(con, "root")
    for path, data in [(f"/admin/users/{root}/role", {"role": "operator"}), (f"/admin/users/{root}/active", {"active": "0"}), (f"/admin/users/{root}/delete", {"confirm_username": "root"})]:
        res = con.post(con.admin, path, data)
        assert res.status_code == 400 and "본인" in res.text, path
    assert create_user(con, "second", "admin").status_code == 303
    other, _ = login_as(con, "second", PW)
    con.post(other, "/admin/account/password", {"current": PW, "new": NEW_PW, "confirm": NEW_PW})
    assert con.post(other, f"/admin/users/{root}/role", {"role": "operator"}).status_code == 303, "with two admins one may demote the other"
    assert con.admin.get("/admin/users").status_code == 303, "demotion ended root's session"
    assert con.admin.get("/admin/users").headers["location"] == "/admin/login"


def test_deleting_a_user_needs_the_username_typed_and_removes_their_tokens(con):
    con.create("main")
    ops_client = con.operator()
    ops_id = uid(con, "ops")
    assert con.post(ops_client, "/admin/tokens", {"name": "t", "scopes": "read", "vaults": "main", "expires_in_days": "30"}).status_code == 200
    with con.state.sessions() as s:
        assert s.scalar(select(ApiToken)) is not None
    assert con.post(con.admin, f"/admin/users/{ops_id}/delete", {"confirm_username": "wrong"}).status_code == 400
    assert uid(con, "ops") == ops_id
    assert con.post(con.admin, f"/admin/users/{ops_id}/delete", {"confirm_username": "ops"}).status_code == 303
    assert uid(con, "ops") is None
    with con.state.sessions() as s:
        assert s.scalar(select(ApiToken)) is None and s.scalar(select(AuthSession).where(AuthSession.user_id == ops_id)) is None


def test_user_actions_are_audited_without_passwords(con):
    create_user(con, "alice", password="a very private pass phrase")
    con.post(con.admin, f"/admin/users/{uid(con, 'alice')}/password", {"password": "another private pass phrase"})
    actions = audit_actions(con)
    assert "user.created" in actions and "user.password_reset" in actions
    blob = " ".join(f"{a.actor} {a.target} {a.detail}" for a in con.audit())
    assert "private pass phrase" not in blob


# --- tokens --------------------------------------------------------------------------------------------------
def make_token(con: Console, client=None, **extra):
    con.create("main") if con.registry.get("main") is None else None
    data = {"name": "my agent", "scopes": "read", "vaults": "main", "expires_in_days": "90", **extra}
    return con.post(client or con.admin, "/admin/tokens", data)


def test_a_new_token_is_shown_exactly_once_with_ready_to_use_client_settings(con):
    res = make_token(con)
    assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
    plain = re.search(r"osk_[A-Za-z0-9_-]{40,}", res.text).group(0)
    assert f"{ORIGIN}/mcp" in res.text and "claude mcp add" in res.text and "bearer_token_env_var" in res.text
    assert "한 번만" in res.text
    listing = con.admin.get("/admin/tokens")
    assert plain not in listing.text and plain[:8] in listing.text, "later pages show only the prefix"
    with con.state.sessions() as s:
        row = s.scalar(select(ApiToken))
    assert plain not in (row.token_hash, row.prefix) and con.state.tokens.verify(plain) is not None
    blob = " ".join(f"{a.actor} {a.target} {a.detail}" for a in con.audit())
    assert plain not in blob and "token.created" in audit_actions(con)


def test_token_creation_validates_scopes_vaults_and_expiry(con):
    con.create("main")
    for overrides in ({"scopes": "admin"}, {"vaults": "nope"}, {"expires_in_days": "0"}, {"name": ""}, {"expires_in_days": "abc"}):
        data = {"name": "t", "scopes": "read", "vaults": "main", "expires_in_days": "30", **overrides}
        assert con.post(con.admin, "/admin/tokens", data).status_code == 400, overrides
    no_vault = con.admin.post("/admin/tokens", data={"csrf_token": con.token(con.admin.get("/admin/account").text), "name": "t", "scopes": "read", "expires_in_days": "30"}, headers={"Origin": ORIGIN})
    assert no_vault.status_code == 400 and "볼트" in no_vault.text
    with con.state.sessions() as s:
        assert s.scalar(select(ApiToken)) is None


def test_multiple_scopes_and_vaults_can_be_selected(con):
    con.create("main")
    con.create("work", path=con.make_vault_dir("work"))
    page = con.admin.get("/admin/tokens")
    assert 'value="main"' in page.text and 'value="work"' in page.text
    token = con.token(page.text)
    res = con.admin.post("/admin/tokens", data={"csrf_token": token, "name": "both", "scopes": ["read", "write"], "vaults": ["main", "work"], "expires_in_days": ""}, headers={"Origin": ORIGIN})
    assert res.status_code == 200
    plain = re.search(r"osk_[A-Za-z0-9_-]{40,}", res.text).group(0)
    info = con.state.tokens.verify(plain)
    assert info.scopes == {"read", "write"} and info.vault_slugs == {"main", "work"}
    with con.state.sessions() as s:
        assert s.scalar(select(ApiToken.expires_at)) is None, "an empty expiry means no expiry"


def test_operators_see_and_revoke_only_their_own_tokens(con):
    ops = con.operator()
    make_token(con)  # the admin's
    make_token(con, ops, name="ops token")
    assert "ops token" in ops.get("/admin/tokens").text and "my agent" not in ops.get("/admin/tokens").text
    everything = con.admin.get("/admin/tokens").text
    assert "ops token" in everything and "my agent" in everything and "ops" in everything
    with con.state.sessions() as s:
        tokens = {t.name: t.id for t in s.scalars(select(ApiToken))}
    assert con.post(ops, f"/admin/tokens/{tokens['my agent']}/revoke").status_code == 404
    assert con.post(ops, f"/admin/tokens/{tokens['ops token']}/revoke").status_code == 303
    assert con.post(con.admin, f"/admin/tokens/{tokens['my agent']}/revoke").status_code == 303
    assert "폐기됨" in con.admin.get("/admin/tokens").text
    assert {"token.revoked"} <= set(audit_actions(con))


def test_revoking_stops_the_token_immediately(con):
    res = make_token(con)
    plain = re.search(r"osk_[A-Za-z0-9_-]{40,}", res.text).group(0)
    assert con.state.tokens.verify(plain)
    with con.state.sessions() as s:
        token_id = s.scalar(select(ApiToken.id))
    con.post(con.admin, f"/admin/tokens/{token_id}/revoke")
    assert con.state.tokens.verify(plain) is None


def test_token_routes_need_csrf_and_a_login(con):
    con.create("main")
    assert con.anon.get("/admin/tokens").status_code == 303
    assert con.post(con.admin, "/admin/tokens", {"name": "t", "scopes": "read", "vaults": "main"}, csrf=False).status_code == 403
    assert con.post(con.admin, "/admin/tokens/abc/revoke", {}, csrf=False).status_code == 403


# --- audit ---------------------------------------------------------------------------------------------------------
def test_audit_page_lists_filters_paginates_and_escapes(con):
    with con.state.sessions() as s:
        for i in range(120):
            s.add(AuditLog(actor="bot", action="test.event" if i % 2 else "other.event", target=f"item-{i}", ip="203.0.113.1"))
        s.add(AuditLog(actor="<script>alert(1)</script>", action="x.xss", target="<img src=x onerror=alert(1)>"))
        s.commit()
    first = con.admin.get("/admin/audit")
    assert first.status_code == 200 and first.text.count("<tr>") == 51, "a header row and exactly one page of 50"
    assert "<script>alert(1)</script>" not in first.text and "<img src=x" not in first.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in first.text, "the hostile actor is shown, escaped"
    second = con.admin.get("/admin/audit?page=2")
    assert second.status_code == 200 and "item-" in second.text and first.text != second.text
    filtered = con.admin.get("/admin/audit?action=test.")
    assert "test.event" in filtered.text and "other.event" not in filtered.text
    assert con.admin.get("/admin/audit?page=-3").status_code == 200
    assert con.admin.get("/admin/audit?page=abc").status_code == 200
    assert con.admin.get("/admin/audit?page=999999999").status_code == 200
    assert con.admin.get("/admin/audit?action=" + "x" * 500).status_code == 200


def test_the_audit_log_never_contains_secrets_after_a_full_workflow(con):
    create_user(con, "alice", password="pass phrase number one")
    make_token(con)
    page = con.admin.get("/admin/audit").text
    assert "pass phrase number one" not in page and not re.search(r"osk_[A-Za-z0-9_-]{40,}", page)


# --- account ---------------------------------------------------------------------------------------------------------
def test_logging_out_other_sessions_keeps_the_current_one(con):
    other = con.client()
    page = other.get("/admin/login")
    other.post("/admin/login", data={"csrf_token": con.token(page.text), "username": "root", "password": PW}, headers={"Origin": ORIGIN})
    assert other.get("/admin/").status_code == 200
    assert con.post(con.admin, "/admin/account/logout-others", {}).status_code == 303
    assert con.admin.get("/admin/").status_code == 200
    assert other.get("/admin/").status_code == 303
    assert "auth.logout_others" in audit_actions(con)


def test_operators_are_offered_and_accepted_read_scope_only(con):
    con.create("main")
    ops = con.operator()
    page = ops.get("/admin/tokens").text
    assert 'value="read"' in page and 'value="write"' not in page
    assert 'value="write"' in con.admin.get("/admin/tokens").text
    res = con.post(ops, "/admin/tokens", {"name": "t", "scopes": "write", "vaults": "main", "expires_in_days": "30"})
    assert res.status_code == 400 and "관리자" in res.text
    with con.state.sessions() as s:
        assert s.scalar(select(ApiToken)) is None
