"""Vault, rules, sync-settings and theme administration over HTTP (stage 5c)."""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from obsidian_share.app_factory import create_production_app
from obsidian_share.core.config import AppSettings
from obsidian_share.core.security import hash_password
from obsidian_share.db.models import ApiToken, AuditLog, SiteSettingsRow, User, Vault
from obsidian_share.sync.stored_credential import unseal
from tests.integration.gitfixtures import commit_push, make_origin, make_runner

PW = "correct horse battery staple"
KEY = "Zq8vN2mXk4Rj7TcYw1BhLp9DsGf3AeUo5VtKiHn6"
TOKEN = "setup-token-0123456789abcdef"
ORIGIN = "http://localhost:8000"
PUBLIC = "---\npublish: true\n---\n"


class Console:
    def __init__(self, tmp_path: Path, **settings_overrides) -> None:
        self.tmp = tmp_path
        self.vaults_root = tmp_path / "vaults"
        self.vaults_root.mkdir(exist_ok=True)
        self.settings = AppSettings(
            _env_file=None, secret_key=KEY, data_dir=tmp_path / "data", setup_token=TOKEN, vaults_root=self.vaults_root,
            **{"rate_limit_public_per_minute": 0, "rate_limit_search_per_minute": 0, "rate_limit_mcp_read_per_minute": 0,
               "rate_limit_mcp_write_per_minute": 0, "rate_limit_mcp_ip_per_minute": 0, **settings_overrides},
        )
        self.app = create_production_app(
            self.settings, runner_factory=lambda _slug: make_runner(tmp_path), url_validator=lambda url: url, env={}
        )
        self.state = self.app.state.admin
        self.registry = self.state.registry
        self.anon = self.client()
        self.admin = self.client()
        self._login_admin()

    def client(self) -> TestClient:
        return TestClient(self.app, base_url=ORIGIN, follow_redirects=False)

    def _login(self, client: TestClient, username: str, password: str) -> None:
        page = client.get("/admin/login")
        res = client.post("/admin/login", data={"csrf_token": self.token(page.text), "username": username, "password": password}, headers={"Origin": ORIGIN})
        assert res.status_code == 303, res.text

    def _login_admin(self) -> None:
        page = self.admin.get("/admin/setup")
        res = self.admin.post(
            "/admin/setup",
            data={"csrf_token": self.token(page.text), "setup_token": TOKEN, "username": "root", "password": PW, "confirm": PW},
            headers={"Origin": ORIGIN},
        )
        assert res.status_code == 303
        self._login(self.admin, "root", PW)

    def operator(self) -> TestClient:
        with self.state.sessions() as s:
            if s.scalar(select(User).where(User.username_key == "ops")) is None:
                s.add(User(username="ops", username_key="ops", password_hash=hash_password(PW), role="operator"))
                s.commit()
        client = self.client()
        self._login(client, "ops", PW)
        return client

    @staticmethod
    def token(html: str) -> str:
        match = re.search(r'name="csrf_token" value="([^"]+)"', html)
        assert match, "no csrf_token on the page"
        return match.group(1)

    def post(self, client: TestClient, path: str, data: dict | None = None, *, csrf: bool = True, origin: str | None = ORIGIN):
        payload = dict(data or {})
        if csrf:
            payload["csrf_token"] = self.token(client.get("/admin/account").text)
        return client.post(path, data=payload, headers={"Origin": origin} if origin else {})

    def make_vault_dir(self, name: str = "main", notes: dict[str, str] | None = None) -> Path:
        path = self.vaults_root / name
        path.mkdir(parents=True, exist_ok=True)
        for rel, text in (notes or {"Home.md": PUBLIC + "# Home\nhello\n"}).items():
            target = path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        return path

    def create(self, slug: str = "main", *, path: Path | None = None, **extra):
        path = path or self.make_vault_dir(slug)
        data = {"slug": slug, "name": slug.title(), "source_type": "local", "local_path": str(path), "git_url": "", "branch": "main", **extra}
        return self.post(self.admin, "/admin/vaults", data)

    def rows(self) -> list[Vault]:
        with self.state.sessions() as s:
            return list(s.scalars(select(Vault).order_by(Vault.slug)))

    def audit(self) -> list[AuditLog]:
        with self.state.sessions() as s:
            return list(s.scalars(select(AuditLog).order_by(AuditLog.id)))


@pytest.fixture
def con(tmp_path) -> Console:
    return Console(tmp_path)


RULES = {
    "default_policy": "opt_in", "frontmatter_keys": "publish", "public_tags": "public, publish",
    "private_tags": "private, draft", "include_globs": "", "exclude_globs": ".obsidian/**\ntemplates/**",
}
SYNC = {
    "pull_interval": "60", "push_debounce": "5", "auto_push": "on", "sync_owner": "server",
    "max_push_attempts": "3", "retry_backoff": "2", "max_delete_ratio": "0.5", "min_files_for_delete_guard": "10",
}


# --- access control -------------------------------------------------------------------------------
def test_anonymous_visitors_are_redirected_from_every_vault_route(con):
    con.create()
    for method, path in [("get", "/admin/vaults"), ("get", "/admin/vaults/main"), ("get", "/admin/theme"), ("get", "/admin/vaults/new")]:
        res = getattr(con.anon, method)(path)
        assert res.status_code == 303 and res.headers["location"] == "/admin/login", path
    for path in ["/admin/vaults/main/rules", "/admin/vaults/main/sync-settings", "/admin/vaults/main/delete", "/admin/theme"]:
        res = con.anon.post(path, data={"csrf_token": "x"}, headers={"Origin": ORIGIN})
        assert res.status_code == 303, path


ADMIN_ONLY = [
    ("/admin/vaults", {"slug": "x", "name": "x", "source_type": "local", "local_path": "/tmp/x"}),
    ("/admin/vaults/main/source", {"name": "n", "branch": "main"}),
    ("/admin/vaults/main/enabled", {"enabled": "on"}),
    ("/admin/vaults/main/default", {}),
    ("/admin/vaults/main/test-connection", {"git_url": "https://github.com/x/y.git"}),
    ("/admin/vaults/main/delete", {"confirm_slug": "main"}),
]


@pytest.mark.parametrize("path,data", ADMIN_ONLY)
def test_operators_cannot_use_admin_only_actions(con, path, data):
    con.create()
    ops = con.operator()
    res = con.post(ops, path, data)
    assert res.status_code == 403
    assert len(con.rows()) == 1 and con.registry.get("main") is not None


def test_operators_can_view_and_use_the_allowed_actions(con):
    con.create()
    ops = con.operator()
    assert ops.get("/admin/vaults").status_code == 200 and ops.get("/admin/vaults/main").status_code == 200
    assert ops.get("/admin/vaults/new").status_code == 403
    assert con.post(ops, "/admin/vaults/main/rules", RULES).status_code == 303
    assert con.post(ops, "/admin/vaults/main/sync-settings", SYNC).status_code == 303
    assert con.post(ops, "/admin/vaults/main/sync-now").status_code == 303
    theme = {"site_title": "Ops Title", "preset": "nord", "accent_color": "#336699", "default_mode": "dark", "footer_text": "", "logo_url": ""}
    assert con.post(ops, "/admin/theme", theme).status_code == 303


ALL_POSTS = [p for p, _ in ADMIN_ONLY] + [
    "/admin/vaults/main/rules", "/admin/vaults/main/rules/preview", "/admin/vaults/main/sync-settings",
    "/admin/vaults/main/sync-now", "/admin/theme",
]


@pytest.mark.parametrize("path", ALL_POSTS)
def test_every_post_needs_the_csrf_token_and_a_same_origin(con, path):
    con.create()
    no_token = con.post(con.admin, path, {}, csrf=False)
    assert no_token.status_code == 403
    wrong = con.admin.post(path, data={"csrf_token": "forged"}, headers={"Origin": ORIGIN})
    assert wrong.status_code == 403
    foreign = con.post(con.admin, path, {}, origin="https://evil.example.com")
    assert foreign.status_code == 403
    assert len(con.rows()) == 1


# --- create ---------------------------------------------------------------------------------------
def test_creating_a_local_vault_registers_serves_and_audits_it(con):
    res = con.create("main")
    assert res.status_code == 303 and res.headers["location"] == "/admin/vaults/main?notice=created"
    runtime = con.registry.get("main")
    assert runtime is not None and runtime.index.paths() == ["Home.md"]
    [row] = con.rows()
    assert (row.slug, row.source_type, row.enabled) == ("main", "local", True)
    assert con.anon.get("/n/Home").status_code == 200, "the public site serves it immediately"
    assert "main" in con.admin.get("/admin/vaults").text
    entry = next(a for a in con.audit() if a.action == "vault.created")
    assert entry.target == "main" and entry.actor == "root"


@pytest.mark.parametrize(
    "overrides,needle",
    [
        ({"slug": "../x"}, "슬러그"), ({"slug": "admin"}, "슬러그"), ({"name": ""}, "이름"),
        ({"local_path": "relative"}, "절대 경로"), ({"branch": "-x"}, "브랜치"),
    ],
)
def test_invalid_create_input_shows_errors_and_persists_nothing(con, overrides, needle):
    path = con.make_vault_dir("main")
    data = {"slug": "main", "name": "Main", "source_type": "local", "local_path": str(path), "git_url": "", "branch": "main", **overrides}
    res = con.post(con.admin, "/admin/vaults", data)
    assert res.status_code == 400 and needle in res.text
    assert con.rows() == [] and con.registry.runtimes() == []


def test_a_path_outside_the_allowed_roots_is_refused_without_persisting(con, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    res = con.create("main", path=outside)
    assert res.status_code == 400 and "허용된 디렉터리" in res.text
    assert con.rows() == [] and con.registry.get("main") is None
    assert str(tmp_path) not in res.text.replace(str(outside), "")  # no other path leaks


def test_duplicate_slugs_are_refused(con):
    con.create("main")
    res = con.create("main", path=con.make_vault_dir("other"))
    assert res.status_code == 400 and "이미" in res.text and len(con.rows()) == 1


def test_a_clone_vault_is_created_from_a_git_url(con, tmp_path):
    origin = make_origin(tmp_path, make_runner(tmp_path), {"a.md": PUBLIC + "from git\n"})
    res = con.post(con.admin, "/admin/vaults", {"slug": "cloned", "name": "Cloned", "source_type": "clone", "local_path": "", "git_url": str(origin), "branch": "main"})
    assert res.status_code == 303
    runtime = con.registry.get("cloned")
    assert runtime.index.paths() == ["a.md"] and runtime.sync_enabled
    assert (con.settings.data_dir / "vaults" / "cloned" / "a.md").exists()


def test_the_credential_is_stored_encrypted_and_never_shown_again(con):
    path = con.make_vault_dir("main")
    token = "ghp_ThisIsASecretToken1234567890"
    res = con.create("main", path=path, credential=token)
    assert res.status_code == 303
    [row] = con.rows()
    assert row.credential_enc and token not in row.credential_enc
    assert unseal(con.state.box.decrypt(row.credential_enc)) == (None, token)
    page = con.admin.get("/admin/vaults/main").text
    assert token not in page and "ghp_" not in page
    assert token not in " ".join(f"{a.target} {a.detail} {a.actor}" for a in con.audit())
    assert con.registry.get("main").config.credential_db_value == token, "the runtime gets the plaintext in memory only"


def test_credential_update_keeps_replaces_or_clears(con):
    con.create("main", credential="first-token-value")
    base = {"name": "Main", "branch": "main", "git_url": "", "local_path": str(con.vaults_root / "main")}
    assert con.post(con.admin, "/admin/vaults/main/source", {**base, "credential": ""}).status_code == 303
    assert unseal(con.state.box.decrypt(con.rows()[0].credential_enc))[1] == "first-token-value", "empty input keeps it"
    assert con.post(con.admin, "/admin/vaults/main/source", {**base, "credential": "second-token-value"}).status_code == 303
    assert unseal(con.state.box.decrypt(con.rows()[0].credential_enc))[1] == "second-token-value"
    assert con.post(con.admin, "/admin/vaults/main/source", {**base, "clear_credential": "on"}).status_code == 303
    assert con.rows()[0].credential_enc is None and con.registry.get("main").config.credential_db_value is None


# --- rules ------------------------------------------------------------------------------------------
NOTES = {"Home.md": PUBLIC + "home\n", "Shared.md": "#shared tagged but not published\n", "Secret.md": "private stuff\n"}


def test_rules_apply_to_the_public_site_immediately_without_rebuilding(con):
    con.create("main", path=con.make_vault_dir("main", NOTES))
    runtime = con.registry.get("main")
    index, snapshot = runtime.index, runtime.index.snapshot()
    assert con.anon.get("/n/Shared").status_code == 404
    res = con.post(con.admin, "/admin/vaults/main/rules", {**RULES, "public_tags": "public, shared"})
    assert res.status_code == 303
    assert con.anon.get("/n/Shared").status_code == 200
    assert runtime.index is index and runtime.index.snapshot() is not snapshot
    assert con.registry.get("main").config.rules.public_tags == ("public", "shared")
    assert con.rows()[0].public_tags == ["public", "shared"]
    assert any(a.action == "vault.rules_updated" and a.target == "main" for a in con.audit())


def test_invalid_rules_change_nothing(con):
    con.create("main", path=con.make_vault_dir("main", NOTES))
    res = con.post(con.admin, "/admin/vaults/main/rules", {**RULES, "include_globs": "/etc/**", "public_tags": "bad tag"})
    assert res.status_code == 400 and "절대 경로" in res.text and "공개 태그" in res.text
    assert con.rows()[0].include_globs == [] and con.rows()[0].public_tags == ["public", "publish"]
    assert con.anon.get("/n/Shared").status_code == 404


def test_the_preview_shows_what_would_change_and_persists_nothing(con):
    con.create("main", path=con.make_vault_dir("main", NOTES))
    res = con.post(con.admin, "/admin/vaults/main/rules/preview", {**RULES, "public_tags": "public, shared"})
    assert res.status_code == 200
    assert "Shared" in res.text and "공개로 바뀝니다" in res.text
    assert "Secret" not in res.text.split("공개로 바뀝니다")[1].split("비공개로")[0], "unchanged notes are not listed as changes"
    assert con.rows()[0].public_tags == ["public", "publish"] and con.anon.get("/n/Shared").status_code == 404


def test_preview_with_invalid_input_reports_the_errors(con):
    con.create("main")
    res = con.post(con.admin, "/admin/vaults/main/rules/preview", {**RULES, "default_policy": "bogus"})
    assert res.status_code == 400 and "기본 정책" in res.text


def test_opt_out_is_admin_only_and_needs_confirmation(con):
    con.create("main", path=con.make_vault_dir("main", NOTES))
    opt_out = {**RULES, "default_policy": "opt_out"}
    assert con.post(con.operator(), "/admin/vaults/main/rules", opt_out).status_code == 400
    assert con.post(con.admin, "/admin/vaults/main/rules", opt_out).status_code == 400
    assert con.rows()[0].default_policy == "opt_in"
    assert con.post(con.admin, "/admin/vaults/main/rules", {**opt_out, "confirm_opt_out": "on"}).status_code == 303
    assert con.rows()[0].default_policy == "opt_out" and con.anon.get("/n/Secret").status_code == 200
    # an operator editing other rules must not be blocked by an existing opt_out
    assert con.post(con.operator(), "/admin/vaults/main/rules", {**opt_out, "private_tags": "private, draft, secret"}).status_code == 303


# --- sync settings ----------------------------------------------------------------------------------------
def test_sync_settings_are_persisted_and_applied_without_a_rebuild(con):
    con.create("main")
    runtime = con.registry.get("main")
    index = runtime.index
    res = con.post(con.operator(), "/admin/vaults/main/sync-settings", {**SYNC, "pull_interval": "300", "auto_push": ""})
    assert res.status_code == 303
    assert runtime.worker is None, "a plain directory has no sync worker; the setting is stored for when it becomes a repository"
    assert con.registry.get("main").config.sync.pull_interval == 300 and con.registry.get("main").index is index
    row = con.rows()[0]
    assert row.pull_interval == 300 and row.auto_push is False


@pytest.mark.parametrize("override", [{"pull_interval": "1"}, {"sync_owner": "nobody"}, {"max_delete_ratio": "5"}, {"pull_interval": "abc"}])
def test_invalid_sync_settings_are_rejected(con, override):
    con.create("main")
    res = con.post(con.admin, "/admin/vaults/main/sync-settings", {**SYNC, **override})
    assert res.status_code == 400 and con.rows()[0].pull_interval == 60.0


# --- source (admin) -----------------------------------------------------------------------------------------
def test_renaming_a_vault_keeps_its_slug_and_url(con):
    con.create("main")
    res = con.post(con.admin, "/admin/vaults/main/source", {"name": "Renamed", "branch": "main", "git_url": "", "local_path": str(con.vaults_root / "main"), "slug": "hijack"})
    assert res.status_code == 303
    assert con.rows()[0].slug == "main" and con.rows()[0].name == "Renamed"
    assert con.registry.get("main").config.name == "Renamed" and con.registry.get("hijack") is None


def test_changing_the_local_path_to_somewhere_forbidden_is_refused_and_keeps_the_old_vault(con, tmp_path):
    con.create("main")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    res = con.post(con.admin, "/admin/vaults/main/source", {"name": "Main", "branch": "main", "git_url": "", "local_path": str(outside)})
    assert res.status_code == 400
    assert con.rows()[0].local_path == str(con.vaults_root / "main") and con.registry.get("main") is not None
    assert con.anon.get("/n/Home").status_code == 200


def test_a_bad_git_url_is_rejected(con):
    con.create("main")
    res = con.post(con.admin, "/admin/vaults/main/source", {"name": "Main", "branch": "main", "git_url": "https://user:pw@github.com/x/y.git", "local_path": str(con.vaults_root / "main")})
    assert res.status_code == 400 and con.rows()[0].git_url is None


# --- enable / default / sync-now / test-connection ------------------------------------------------------------------
def test_disabling_a_vault_hides_it_from_the_public_site(con):
    con.create("main")
    assert con.anon.get("/n/Home").status_code == 200
    assert con.post(con.admin, "/admin/vaults/main/enabled", {}).status_code == 303  # unchecked checkbox == off
    assert con.rows()[0].enabled is False and con.anon.get("/n/Home").status_code == 404
    assert con.post(con.admin, "/admin/vaults/main/enabled", {"enabled": "on"}).status_code == 303
    assert con.anon.get("/n/Home").status_code == 200


def test_default_vault_and_multi_vault_mode(con):
    con.create("one")
    con.create("two", path=con.make_vault_dir("two", {"Two.md": PUBLIC + "two\n"}))
    assert con.anon.get("/n/Home").status_code == 200
    assert con.post(con.admin, "/admin/vaults/two/default").status_code == 303
    assert [r.slug for r in con.rows() if r.is_default] == ["two"]
    assert con.anon.get("/n/Two").status_code == 200 and con.anon.get("/n/Home").status_code == 404
    theme = {"site_title": "T", "preset": "obsidian", "accent_color": "#7c3aed", "default_mode": "system", "footer_text": "", "logo_url": "", "multi_vault": "on"}
    assert con.post(con.admin, "/admin/theme", theme).status_code == 303
    assert con.anon.get("/").text.count("/v/") >= 2, "multi-vault mode lists the vaults"
    assert con.anon.get("/v/one/n/Home").status_code == 200


def test_sync_now_runs_when_no_background_loop_is_active(con, tmp_path):
    origin = make_origin(tmp_path, make_runner(tmp_path), {"a.md": PUBLIC + "a\n"})
    con.post(con.admin, "/admin/vaults", {"slug": "cloned", "name": "C", "source_type": "clone", "local_path": "", "git_url": str(origin), "branch": "main"})
    plugin = tmp_path / "plugin"
    make_runner(tmp_path).run(None, "clone", "-q", str(origin), str(plugin))
    commit_push(make_runner(tmp_path), plugin, "fresh.md", PUBLIC + "arrived\n")
    res = con.post(con.admin, "/admin/vaults/cloned/sync-now")
    assert res.status_code == 303
    assert "fresh.md" in con.registry.get("cloned").index.paths()


def test_test_connection_reports_success_or_a_generic_failure(con, tmp_path):
    origin = make_origin(tmp_path, make_runner(tmp_path))
    con.create("main")
    ok = con.post(con.admin, "/admin/vaults/main/test-connection", {"git_url": str(origin)})
    assert ok.status_code == 200 and "연결 성공" in ok.text
    missing = tmp_path / "missing.git"
    bad = con.post(con.admin, "/admin/vaults/main/test-connection", {"git_url": str(missing)})
    assert bad.status_code == 200 and "연결할 수 없습니다" in bad.text
    # the page echoes the URL the admin typed into the form field; what must not appear is git's own
    # error text (which would carry paths or host details) in the RESULT message
    message = re.search(r'<p class="alert error" role="status">(.*?)</p>', bad.text, re.DOTALL).group(1)
    assert str(tmp_path) not in message and "fatal" not in message.lower() and "does not appear" not in message


# --- delete -------------------------------------------------------------------------------------------------------------
def test_deleting_removes_the_vault_and_token_ranges_but_never_its_files(con):
    path = con.make_vault_dir("main")
    con.create("main", path=path)
    with con.state.sessions() as s:
        owner = s.scalar(select(User))
        vault = s.scalar(select(Vault))
        s.add(ApiToken(name="agent", user_id=owner.id, token_hash="h" * 64, prefix="osk_aaaa", scopes=["read"], vaults=[vault]))
        s.commit()
    assert con.post(con.admin, "/admin/vaults/main/delete", {"confirm_slug": "wrong"}).status_code == 400
    assert con.registry.get("main") is not None
    assert con.post(con.admin, "/admin/vaults/main/delete", {"confirm_slug": "main"}).status_code == 303
    assert con.registry.get("main") is None and con.rows() == []
    assert (path / "Home.md").exists(), "the notes on disk are never deleted"
    with con.state.sessions() as s:
        token = s.scalar(select(ApiToken))
        assert token is not None and token.vaults == []
    assert con.anon.get("/n/Home").status_code == 404
    assert any(a.action == "vault.deleted" for a in con.audit())


# --- theme -------------------------------------------------------------------------------------------------------------------
THEME = {"site_title": "My Notes", "preset": "nord", "accent_color": "#336699", "default_mode": "dark", "footer_text": "made with care", "logo_url": ""}


def test_theme_changes_reach_the_public_site_immediately(con):
    con.create("main")
    assert 'data-theme-preset="obsidian"' in con.anon.get("/n/Home").text
    assert con.post(con.operator(), "/admin/theme", THEME).status_code == 303
    page = con.anon.get("/n/Home").text
    assert 'data-theme-preset="nord"' in page and 'data-default-mode="dark"' in page and "--accent: #336699" in page
    assert "My Notes" in page and "made with care" in page
    with con.state.sessions() as s:
        assert s.get(SiteSettingsRow, 1).preset == "nord"
    assert 'data-theme-preset="nord"' in con.admin.get("/admin/").text, "the console follows the theme too"


@pytest.mark.parametrize("override", [{"preset": "../../x"}, {"accent_color": "red;}</style><script>alert(1)</script>"}, {"site_title": ""}, {"logo_url": "javascript:alert(1)"}])
def test_invalid_theme_values_are_rejected_and_not_stored(con, override):
    res = con.post(con.admin, "/admin/theme", {**THEME, **override})
    assert res.status_code == 400
    with con.state.sessions() as s:
        row = s.get(SiteSettingsRow, 1)
        assert row.preset == "obsidian" and row.accent_color == "#7c3aed"


def test_the_site_title_is_escaped_everywhere(con):
    con.create("main")
    con.post(con.admin, "/admin/theme", {**THEME, "site_title": "<img src=x onerror=alert(1)>", "footer_text": "<script>x</script>"})
    for client, path in [(con.anon, "/n/Home"), (con.admin, "/admin/")]:
        body = client.get(path).text
        assert "<img src=x" not in body and "<script>x</script>" not in body


def test_operators_cannot_toggle_multi_vault(con):
    con.post(con.operator(), "/admin/theme", {**THEME, "multi_vault": "on"})
    with con.state.sessions() as s:
        assert s.get(SiteSettingsRow, 1).multi_vault is False


# --- startup ---------------------------------------------------------------------------------------------------------------------
def test_vaults_in_the_database_are_loaded_at_startup_and_a_broken_one_does_not_stop_the_rest(tmp_path):
    first = Console(tmp_path)
    first.create("good", path=first.make_vault_dir("good"))
    with first.state.sessions() as s:
        s.add(Vault(slug="broken", name="Broken", source_type="local", local_path=str(tmp_path / "vaults" / "missing")))
        s.commit()
    second = create_production_app(first.settings, runner_factory=lambda _s: make_runner(tmp_path), url_validator=lambda u: u, env={})
    registry = second.state.admin.registry
    assert registry.get("good") is not None and registry.get("broken") is None
    assert "broken" in registry.failures()
    client = TestClient(second, base_url=ORIGIN, follow_redirects=False)
    assert client.get("/n/Home").status_code == 200


def test_an_undecryptable_credential_does_not_crash_startup(tmp_path):
    first = Console(tmp_path)
    first.create("main", credential="some-token-value")
    other_key = AppSettings(_env_file=None, secret_key="A" + KEY[1:][::-1], data_dir=first.settings.data_dir, vaults_root=first.vaults_root)
    app = create_production_app(other_key, runner_factory=lambda _s: make_runner(tmp_path), url_validator=lambda u: u, env={})
    runtime = app.state.admin.registry.get("main")
    assert runtime is not None and runtime.config.credential_db_value is None
    assert any("복호화" in w for w in runtime.warnings), "the admin must be told why the vault has no credential"


def test_vault_path_from_the_environment_is_registered_on_first_start(tmp_path):
    vault = tmp_path / "vaults" / "envvault"
    vault.mkdir(parents=True)
    (vault / "Home.md").write_text(PUBLIC + "from env\n")
    settings = AppSettings(_env_file=None, secret_key=KEY, data_dir=tmp_path / "data", vault_path=vault)
    app = create_production_app(settings, runner_factory=lambda _s: make_runner(tmp_path), url_validator=lambda u: u, env={})
    assert app.state.admin.registry.get("main") is not None
    assert TestClient(app).get("/n/Home").status_code == 200
    again = create_production_app(settings, runner_factory=lambda _s: make_runner(tmp_path), url_validator=lambda u: u, env={})
    with again.state.admin.sessions() as s:
        assert len(list(s.scalars(select(Vault)))) == 1, "not registered twice"



def test_an_operator_cannot_widen_publication_or_disable_the_delete_guard_over_http(con):
    con.create("main", path=con.make_vault_dir("main", NOTES))
    ops = con.operator()
    before = (con.rows()[0].include_globs, con.rows()[0].public_tags, con.rows()[0].private_tags)
    for change in ({"include_globs": "**"}, {"public_tags": "public, shared"}, {"private_tags": ""}, {"exclude_globs": ""}):
        res = con.post(ops, "/admin/vaults/main/rules", {**RULES, **change})
        assert res.status_code == 400 and "관리자" in res.text, change
    assert (con.rows()[0].include_globs, con.rows()[0].public_tags, con.rows()[0].private_tags) == before
    assert con.anon.get("/n/Shared").status_code == 404
    stricter = con.post(ops, "/admin/vaults/main/rules", {**RULES, "private_tags": "private, draft, wip"})
    assert stricter.status_code == 303 and "wip" in con.rows()[0].private_tags

    guard = con.rows()[0].max_delete_ratio
    res = con.post(ops, "/admin/vaults/main/sync-settings", {**SYNC, "max_delete_ratio": "1.0", "min_files_for_delete_guard": "10000"})
    assert res.status_code == 400 and "관리자" in res.text and con.rows()[0].max_delete_ratio == guard
    assert con.post(ops, "/admin/vaults/main/sync-settings", {**SYNC, "pull_interval": "120"}).status_code == 303
    assert con.post(con.admin, "/admin/vaults/main/sync-settings", {**SYNC, "max_delete_ratio": "1.0"}).status_code == 303
    assert con.rows()[0].max_delete_ratio == 1.0
