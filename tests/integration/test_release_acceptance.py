"""Things a first-time operator hits (0.1.0 acceptance review): recovery, address changes, hints."""

import asyncio
import subprocess
from dataclasses import replace
from pathlib import Path

from obsidian_share.admin.vault_admin import VaultAdmin
from obsidian_share.app_factory import create_production_app
from obsidian_share.db.models import Vault
from obsidian_share.sync.stored_credential import seal, unseal
from tests.integration.gitfixtures import make_origin, make_runner
from tests.integration.test_admin_vaults import PUBLIC, Console


def _origin(tmp_path: Path, name: str, branch: str = "main") -> str:
    base = tmp_path / f"origin-{name}"
    base.mkdir()
    origin = make_origin(base, make_runner(tmp_path), {"Home.md": PUBLIC + f"# {name}\n"})
    if branch != "main":
        subprocess.run(["git", "-C", str(origin), "branch", "-m", "main", branch], check=True)
    return f"file://{origin}"


def test_a_vault_that_could_not_be_loaded_is_loaded_by_sync_now_once_its_cause_is_fixed(tmp_path):
    first = Console(tmp_path)
    first.create("good", path=first.make_vault_dir("good"))
    missing = tmp_path / "vaults" / "later"
    with first.state.sessions() as s:
        s.add(Vault(slug="later", name="Later", source_type="local", local_path=str(missing)))
        s.commit()
    second = create_production_app(first.settings, runner_factory=lambda _s: make_runner(tmp_path), url_validator=lambda u: u, env={})
    registry = second.state.admin.registry
    admin = VaultAdmin(second.state.admin)
    assert registry.get("later") is None and "later" in registry.failures()
    assert asyncio.run(admin.sync_now("later", actor="t", ip="127.0.0.1")) == "reload_failed", "still missing: told so, no crash"
    first.make_vault_dir("later")  # the operator fixes the cause
    assert asyncio.run(admin.sync_now("later", actor="t", ip="127.0.0.1")) == "reloaded"
    assert registry.get("later") is not None and "later" not in registry.failures()


def test_a_creation_that_fails_leaves_nothing_on_the_dashboard(tmp_path):
    con = Console(tmp_path)
    res = con.create("ghost", source_type="clone", git_url=f"file://{tmp_path}/does-not-exist.git", local_path="")
    assert res.status_code == 400
    assert "ghost" not in con.registry.failures() and con.rows() == []
    assert "복제하지 못했습니다" in res.text and "저장소를 찾을 수 없습니다" in res.text, "a reason an operator can act on"
    assert "exit 128" not in res.text and "does not appear" not in res.text, "not git's exit code or its own words"


def test_changing_the_address_of_a_cloned_vault_moves_its_remote_instead_of_turning_it_read_only(tmp_path):
    tmp_path = tmp_path.resolve()
    con = Console(tmp_path)
    first, second = _origin(tmp_path, "a"), _origin(tmp_path, "b")
    assert con.create("c", source_type="clone", git_url=first, local_path="").status_code == 303
    runtime = con.registry.get("c")
    assert runtime is not None and runtime.write_blocker() is None
    form = {"name": "C", "branch": "main", "git_url": second, "local_path": ""}
    assert con.post(con.admin, "/admin/vaults/c/source", form).status_code == 303
    runtime = con.registry.get("c")
    assert runtime is not None and runtime.read_only_reason is None, runtime.read_only_reason
    assert runtime.repo is not None and runtime.repo.remote_url() == second
    assert con.rows()[0].git_url == second


def test_an_address_or_branch_that_does_not_work_is_refused_and_nothing_changes(tmp_path):
    tmp_path = tmp_path.resolve()
    con = Console(tmp_path)
    first = _origin(tmp_path, "a")
    assert con.create("c", source_type="clone", git_url=first, local_path="").status_code == 303
    nowhere = con.post(con.admin, "/admin/vaults/c/source", {"name": "C", "branch": "main", "git_url": f"file://{tmp_path}/nowhere.git", "local_path": ""})
    assert nowhere.status_code == 400 and "연결할 수 없습니다" in nowhere.text
    wrong_branch = con.post(con.admin, "/admin/vaults/c/source", {"name": "C", "branch": "no-such-branch", "git_url": first, "local_path": ""})
    assert wrong_branch.status_code == 400 and "no-such-branch" in wrong_branch.text and "브랜치가 없습니다" in wrong_branch.text
    assert con.rows()[0].git_url == first and con.rows()[0].branch == "main"
    runtime = con.registry.get("c")
    assert runtime is not None and runtime.write_blocker() is None


def test_a_second_vault_says_why_the_site_does_not_show_it(tmp_path):
    con = Console(tmp_path)
    con.create("main")
    con.create("wiki")
    page = con.admin.get("/admin/vaults/wiki").text
    assert "다중 볼트 모드가 꺼져 있어" in page and "/v/wiki/" in page
    assert "다중 볼트 모드가 꺼져 있어" not in con.admin.get("/admin/vaults/main").text, "the default vault is on the site"
    assert con.anon.get("/v/wiki/").status_code == 404, "the premise: it really is invisible"


def test_the_public_search_box_tells_the_visitor_when_it_is_throttled_or_broken():
    script = (Path(__file__).parents[2] / "src/obsidian_share/static/js/search.js").read_text(encoding="utf-8")
    assert "r.status === 429" in script and "검색 요청이 너무 많습니다" in script and "검색할 수 없습니다" in script
    assert "}, 350);" in script, "keystrokes are debounced harder than the default per-address search budget"


# --- a repository's FIRST commit must never clash with history somewhere else ---------------------------------------------------------
def _bare_log(bare: Path) -> str:
    return subprocess.run(["git", "-C", str(bare), "log", "main", "-1", "--format=%s"], capture_output=True, text=True, check=False).stdout.strip()


def test_the_template_of_a_new_vault_reaches_an_empty_remote_with_the_next_sync(tmp_path):
    from tests.integration.test_vault_kinds import WIKI, fresh_repo

    tmp_path = tmp_path.resolve()
    con = Console(tmp_path)
    work = fresh_repo(tmp_path)
    assert con.create("fresh", path=work, scaffold="on", **WIKI).status_code == 303
    runtime = con.registry.get("fresh")
    assert runtime is not None and runtime.worker is not None
    report = runtime.worker.sync_once()
    assert report.outcome in {"synced", "pushed"}, report
    assert _bare_log(tmp_path / "fresh-origin.git") == "chore: scaffold LLM wiki", "the empty remote got its first commit (a fetch of a branch it does not have used to stop the sync)"


def test_an_unreachable_remote_is_not_taken_for_an_empty_one(tmp_path):
    from tests.integration.test_vault_kinds import WIKI, fresh_repo

    tmp_path = tmp_path.resolve()
    con = Console(tmp_path)
    work = fresh_repo(tmp_path)
    (tmp_path / "fresh-origin.git").rename(tmp_path / "gone.git")  # the remote cannot be reached at all
    res = con.create("fresh", path=work, scaffold="on", **WIKI)
    assert res.status_code == 303 and "notice=created_scaffold_skipped_remote_unknown" in res.headers["location"]
    assert not (work / "wiki").exists(), "unknown is not empty: no first commit that might clash with history on the remote"
    assert subprocess.run(["git", "-C", str(work), "rev-parse", "-q", "--verify", "HEAD"], capture_output=True, check=False).returncode != 0


def test_a_repository_without_commits_may_not_be_written_to_until_its_remote_has_been_asked(tmp_path):
    from tests.integration.test_vault_kinds import fresh_repo

    tmp_path = tmp_path.resolve()
    con = Console(tmp_path)
    work = fresh_repo(tmp_path)
    assert con.create("fresh", path=work).status_code == 303
    runtime = con.registry.get("fresh")
    assert runtime is not None and runtime.worker is not None
    assert runtime.write_blocker(), "never fetched: a root commit could clash with history on the remote"
    runtime.worker.sync_once()  # asks the remote: it answers and has no such branch
    assert runtime.write_blocker() is None, "now the first commit is safe"


def test_a_repository_without_commits_whose_remote_has_history_is_told_to_pull_first(tmp_path):
    from tests.integration.test_vault_kinds import fresh_repo

    tmp_path = tmp_path.resolve()
    con = Console(tmp_path)
    work = fresh_repo(tmp_path, remote_history=True)
    assert con.create("fresh", path=work).status_code == 303
    runtime = con.registry.get("fresh")
    assert runtime is not None and runtime.worker is not None
    report = runtime.worker.sync_once()
    assert report.outcome == "attention" and "git pull" in (runtime.worker.status().last_error or "")
    assert runtime.write_blocker(), "and nothing can be committed in the meantime"


# --- a stored token goes to the host it was given for, and only there ---------------------------------------------------------------
def test_changing_the_host_of_a_vault_does_not_offer_the_stored_token_to_the_new_host(tmp_path, monkeypatch):
    from sqlalchemy import select

    from obsidian_share.admin.forms import FormError

    con = Console(tmp_path)
    con.create("main")
    with con.state.sessions() as session:
        row = session.scalar(select(Vault).where(Vault.slug == "main"))
        row.git_url = "https://old.example/x.git"
        row.credential_enc = con.state.box.encrypt("the-stored-token")
        session.commit()
    admin = VaultAdmin(con.state)
    local = Path(con.rows()[0].local_path)
    seen: list[str | None] = []

    def fake_test(config, url, branch=None):
        seen.append(config.credential_db_value)
        return False, "연결할 수 없습니다"

    monkeypatch.setattr(con.registry, "test_connection", fake_test)

    async def change(url: str, credential: str | None = None) -> str:
        try:
            await admin.update_source("main", name="Main", branch="main", git_url=url, local_path=local, credential=credential, clear_credential=False, actor="t", ip="127.0.0.1")
        except FormError as exc:
            return "; ".join(exc.errors)
        return "saved"

    other_host = asyncio.run(change("https://evil.example/y.git"))
    assert seen[-1] is None, "the stored token was not carried to the new host"
    assert "다른 호스트로 보내지 않습니다" in other_host
    typed = asyncio.run(change("https://new.example/y.git", credential="a-token-for-the-new-host"))
    assert seen[-1] == "a-token-for-the-new-host", "the token typed for the new host is the one that is tried"
    same_host = asyncio.run(change("https://old.example/other.git"))
    assert seen[-1] == "the-stored-token" and "다른 호스트" not in same_host, "the same host keeps its token"
    assert typed.startswith("연결할 수 없습니다")


def test_the_old_token_leaves_the_database_when_the_host_changes_so_a_restart_cannot_send_it_to_the_new_host(tmp_path, monkeypatch):
    from sqlalchemy import select

    con = Console(tmp_path)
    con.create("main")
    with con.state.sessions() as session:
        row = session.scalar(select(Vault).where(Vault.slug == "main"))
        row.git_url = "https://old.example/x.git"
        row.credential_enc = con.state.box.encrypt("the-stored-token")
        session.commit()
    admin = VaultAdmin(con.state)
    local = Path(con.rows()[0].local_path)
    monkeypatch.setattr(con.registry, "test_connection", lambda config, url, branch=None, *, ambient=True: (True, "ok"))

    def stored() -> str | None:
        with con.state.sessions() as session:
            enc = session.scalar(select(Vault.credential_enc).where(Vault.slug == "main"))
        return unseal(con.state.box.decrypt(enc))[1] if enc else None

    async def change(url: str, credential: str | None = None) -> None:
        await admin.update_source("main", name="Main", branch="main", git_url=url, local_path=local, credential=credential, clear_credential=False, actor="t", ip="127.0.0.1")

    asyncio.run(change("https://old.example/other.git"))
    assert stored() == "the-stored-token", "the same host keeps its token"
    asyncio.run(change("https://new.example/y.git"))
    assert stored() is None, "a different host: the old token is GONE from the database, not just ignored in memory"
    asyncio.run(change("https://third.example/z.git", credential="a-token-for-the-third-host"))
    assert stored() == "a-token-for-the-third-host", "a token typed for the new host is the one that is kept"


def _config_for(con: Console, url: str | None):
    runtime = con.registry.get("main")
    assert runtime is not None
    return runtime.config.model_copy(update={"git_url": url}) if hasattr(runtime.config, "model_copy") else runtime.config


def test_an_environment_or_secret_file_token_is_released_only_to_a_listed_host_at_the_moment_it_is_used(tmp_path):
    """The token carries no host of its own. Checking once, when an address is saved, would miss a token that appears
    later or an address changed some other way: the rule is applied where the token is handed over."""
    con = Console(tmp_path)
    con.create("main")
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    con.registry._secrets_dir = secrets
    config = _config_for(con, None)

    def token_for(url: str) -> str | None:
        auth = con.registry.auth_for(config, url)
        return auth.credential.token if auth else None

    con.registry._env = {"GIT_PAT_MAIN": "an-environment-token"}
    assert token_for("https://old.example/x.git") is None, "no list: nothing is released (fail closed)"
    con.registry._env = {"GIT_PAT_MAIN": "an-environment-token", "GIT_PAT_ALLOWED_HOSTS": "Old.Example"}
    assert token_for("https://old.example/x.git") == "an-environment-token", "listed (case-insensitive)"
    assert token_for("https://evil.example/y.git") is None, "a host nobody listed never receives it, however it got there"
    con.registry._env = {"GIT_PAT_ALLOWED_HOSTS": "old.example"}
    assert token_for("https://old.example/x.git") is None, "premise: no token at all"
    (secrets / "git_pat_main").write_text("a-secret-file-token\n", encoding="utf-8")  # it appears AFTER the address was saved
    assert token_for("https://old.example/x.git") == "a-secret-file-token"
    assert token_for("https://evil.example/y.git") is None, "and it still does not reach a host that is not listed"


def test_clearing_the_address_also_drops_the_token_stored_for_it(tmp_path, monkeypatch):
    from sqlalchemy import select

    con = Console(tmp_path)
    con.create("main")
    with con.state.sessions() as session:
        row = session.scalar(select(Vault).where(Vault.slug == "main"))
        row.git_url = "https://old.example/x.git"
        row.credential_enc = con.state.box.encrypt("the-stored-token")
        session.commit()
    admin = VaultAdmin(con.state)
    local = Path(con.rows()[0].local_path)
    monkeypatch.setattr(con.registry, "test_connection", lambda config, url, branch=None, *, ambient=True: (True, "ok"))
    asyncio.run(admin.update_source("main", name="Main", branch="main", git_url=None, local_path=local, credential=None, clear_credential=False, actor="t", ip="127.0.0.1"))
    with con.state.sessions() as session:
        assert session.scalar(select(Vault.credential_enc).where(Vault.slug == "main")) is None, "no address, no token: a later save of another host finds nothing to send"


def test_a_listed_host_is_tested_with_the_environment_token_so_a_private_repository_can_be_saved(tmp_path, monkeypatch):
    """An environment token is released to a host the operator listed, and that is exactly the token a private
    repository needs for its connection test: it must not be switched off there. (The connection test
    is replaced, but by one that resolves the credential the way the real one does, so what it is handed is checked.)"""
    con = Console(tmp_path)
    con.create("main")  # no address at all
    admin = VaultAdmin(con.state)
    local = Path(con.rows()[0].local_path)
    con.registry._env = {"GIT_PAT_MAIN": "an-environment-token", "GIT_PAT_ALLOWED_HOSTS": "private.example"}
    tried: list[str | None] = []

    def resolving_test(config, url, branch=None):
        auth = con.registry.auth_for(config, url)
        tried.append(auth.credential.token if auth else None)
        return (auth is not None, "ok" if auth else "접근 권한이 없습니다")

    monkeypatch.setattr(con.registry, "test_connection", resolving_test)
    asyncio.run(admin.update_source("main", name="Main", branch="main", git_url="https://private.example/x.git", local_path=local, credential=None, clear_credential=False, actor="t", ip="127.0.0.1"))
    assert tried == ["an-environment-token"], "the private repository was tested with the token provisioned for it"
    assert con.rows()[0].git_url == "https://private.example/x.git"


def test_a_stored_token_is_bound_to_the_host_it_was_typed_for_and_released_only_there(tmp_path):
    con = Console(tmp_path)
    con.create("main")
    sealed = seal("Github.com", "typed-token")
    assert unseal(sealed) == ("github.com", "typed-token") and unseal("a-plain-legacy-token") == (None, "a-plain-legacy-token")
    config = con.registry.get("main").config
    bound = replace(config, credential_db_value="typed-token", credential_host="github.com")

    def token_for(url: str, cfg=bound) -> str | None:
        auth = con.registry.auth_for(cfg, url)
        return auth.credential.token if auth else None

    assert token_for("https://github.com/x/y.git") == "typed-token"
    assert token_for("https://evil.example/y.git") is None, "whatever put the vault on another host, the token stays behind"
    unbound = replace(config, credential_db_value="typed-token", credential_host=None)
    assert token_for("https://anywhere.example/y.git", unbound) is None, "a token with no recorded host goes nowhere (fail closed)"


def test_the_token_is_stored_with_its_host_and_dropped_when_the_folder_of_a_local_vault_changes(tmp_path, monkeypatch):
    from sqlalchemy import select

    con = Console(tmp_path)
    other = con.make_vault_dir("other")
    con.create("main", path=con.make_vault_dir("main"), credential="typed-token")
    admin = VaultAdmin(con.state)
    monkeypatch.setattr(con.registry, "test_connection", lambda config, url, branch=None: (True, "ok"))

    def stored() -> tuple[str | None, str] | None:
        with con.state.sessions() as session:
            enc = session.scalar(select(Vault.credential_enc).where(Vault.slug == "main"))
        return unseal(con.state.box.decrypt(enc)) if enc else None

    assert stored() == (None, "typed-token"), "typed without an address: no host to record"
    here = Path(con.rows()[0].local_path)
    asyncio.run(admin.update_source("main", name="Main", branch="main", git_url=None, local_path=here, credential=None, clear_credential=False, actor="t", ip="127.0.0.1"))
    assert stored() == (None, "typed-token"), "the same folder, spelled the same: kept"
    asyncio.run(admin.update_source("main", name="Main", branch="main", git_url=None, local_path=other, credential=None, clear_credential=False, actor="t", ip="127.0.0.1"))
    assert stored() is None, "another folder may carry another remote: the token does not go along"


def _stored_of(con: Console, slug: str = "main") -> tuple[str | None, str] | None:
    from sqlalchemy import select

    with con.state.sessions() as session:
        enc = session.scalar(select(Vault.credential_enc).where(Vault.slug == slug))
    return unseal(con.state.box.decrypt(enc)) if enc else None


def test_the_host_is_recorded_with_the_token_when_a_vault_is_created_with_an_address(tmp_path):
    con = Console(tmp_path)
    res = con.create("main", git_url="https://GitHub.com/x/y.git", credential="typed-token")
    assert res.status_code == 303, res.text[:200]
    assert _stored_of(con) == ("github.com", "typed-token")
    assert con.registry.get("main").config.credential_host == "github.com"


def test_the_host_is_recorded_when_a_token_is_typed_with_a_new_address(tmp_path, monkeypatch):
    con = Console(tmp_path)
    con.create("main")
    admin = VaultAdmin(con.state)
    local = Path(con.rows()[0].local_path)
    monkeypatch.setattr(con.registry, "test_connection", lambda config, url, branch=None: (True, "ok"))
    asyncio.run(admin.update_source("main", name="Main", branch="main", git_url="https://New.example/y.git", local_path=local, credential="typed-token", clear_credential=False, actor="t", ip="127.0.0.1"))
    assert _stored_of(con) == ("new.example", "typed-token")
    assert con.registry.get("main").config.credential_host == "new.example"


def test_a_token_stored_before_hosts_were_recorded_is_bound_to_the_address_the_vault_has(tmp_path):
    from sqlalchemy import select

    con = Console(tmp_path)
    con.create("main")
    with con.state.sessions() as session:
        row = session.scalar(select(Vault).where(Vault.slug == "main"))
        row.git_url = "https://old.example/x.git"
        row.credential_enc = con.state.box.encrypt("a-legacy-plain-token")  # no host marker, as an earlier version stored it
        session.commit()
    row = con.rows()[0]
    config, _warnings = VaultAdmin(con.state).config_of(row)
    assert config.credential_db_value == "a-legacy-plain-token" and config.credential_host == "old.example"
    assert con.registry.auth_for(config, "https://evil.example/y.git") is None
    assert con.registry.auth_for(config, "https://old.example/x.git").credential.token == "a-legacy-plain-token"


def test_a_token_typed_for_a_vault_without_an_address_is_bound_to_the_folders_remote_and_stays_there_after_a_restart(tmp_path):
    """The gate's case: no address, so the host comes from the folder's own remote at the moment the token is typed.
    A restart after .git/config was edited must not hand the token to the new remote."""
    from sqlalchemy import select

    con = Console(tmp_path)
    runner = make_runner(tmp_path)
    folder = con.make_vault_dir("main")
    runner.run(folder, "init", "-q")
    runner.run(folder, "add", "-A")
    runner.run(folder, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init", "--no-verify")
    runner.run(folder, "remote", "add", "origin", "https://old.example/x.git")
    assert con.create("main", path=folder, credential="typed-token").status_code == 303
    assert _stored_of(con) == ("old.example", "typed-token"), "the host of the folder's remote, recorded with the token"
    assert con.registry.get("main").config.credential_host == "old.example"
    runner.run(folder, "remote", "set-url", "origin", "https://evil.example/y.git")  # edited while the app was down
    config, _warnings = VaultAdmin(con.state).config_of(con.rows()[0])  # what a restart loads
    assert config.credential_host == "old.example" and config.credential_db_value == "typed-token"
    assert con.registry.auth_for(config, "https://evil.example/y.git") is None, "the new remote does not get it"
    assert con.registry.auth_for(config, "https://old.example/x.git").credential.token == "typed-token"
    with con.state.sessions() as session:  # an older row (no host, no address): used by nobody
        row = session.scalar(select(Vault).where(Vault.slug == "main"))
        row.credential_enc = con.state.box.encrypt("a-legacy-plain-token")
        session.commit()
    legacy, _ = VaultAdmin(con.state).config_of(con.rows()[0])
    assert legacy.credential_host is None and con.registry.auth_for(legacy, "https://old.example/x.git") is None


def test_a_token_typed_later_for_a_vault_without_an_address_is_bound_to_the_folders_remote_too(tmp_path, monkeypatch):
    con = Console(tmp_path)
    runner = make_runner(tmp_path)
    folder = con.make_vault_dir("main")
    runner.run(folder, "init", "-q")
    runner.run(folder, "add", "-A")
    runner.run(folder, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init", "--no-verify")
    runner.run(folder, "remote", "add", "origin", "https://old.example/x.git")
    assert con.create("main", path=folder).status_code == 303
    assert _stored_of(con) is None
    admin = VaultAdmin(con.state)
    monkeypatch.setattr(con.registry, "test_connection", lambda config, url, branch=None: (True, "ok"))
    asyncio.run(admin.update_source("main", name="Main", branch="main", git_url=None, local_path=Path(con.rows()[0].local_path), credential="typed-later", clear_credential=False, actor="t", ip="127.0.0.1"))
    assert _stored_of(con) == ("old.example", "typed-later")
    assert con.registry.get("main").config.credential_host == "old.example"


def test_typing_the_same_token_again_gives_an_unbound_one_its_host_back(tmp_path, monkeypatch):
    from sqlalchemy import select

    con = Console(tmp_path)
    runner = make_runner(tmp_path)
    folder = con.make_vault_dir("main")
    runner.run(folder, "init", "-q")
    runner.run(folder, "add", "-A")
    runner.run(folder, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init", "--no-verify")
    runner.run(folder, "remote", "add", "origin", "https://old.example/x.git")
    assert con.create("main", path=folder).status_code == 303
    with con.state.sessions() as session:  # as an earlier version stored it: no host marker
        row = session.scalar(select(Vault).where(Vault.slug == "main"))
        row.credential_enc = con.state.box.encrypt("the-same-token")
        session.commit()
    admin = VaultAdmin(con.state)
    monkeypatch.setattr(con.registry, "test_connection", lambda config, url, branch=None: (True, "ok"))
    asyncio.run(admin.update_source("main", name="Main", branch="main", git_url=None, local_path=Path(con.rows()[0].local_path), credential="the-same-token", clear_credential=False, actor="t", ip="127.0.0.1"))
    assert _stored_of(con) == ("old.example", "the-same-token"), "the value did not change, the binding did"
