"""Things a first-time operator hits (0.1.0 acceptance review): recovery, address changes, hints."""

import asyncio
import subprocess
from pathlib import Path

from obsidian_share.admin.vault_admin import VaultAdmin
from obsidian_share.app_factory import create_production_app
from obsidian_share.db.models import Vault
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
    seen: list[tuple[str | None, bool]] = []

    def fake_test(config, url, branch=None, *, ambient=True):
        seen.append((config.credential_db_value, ambient))
        return False, "연결할 수 없습니다"

    monkeypatch.setattr(con.registry, "test_connection", fake_test)

    async def change(url: str, credential: str | None = None) -> str:
        try:
            await admin.update_source("main", name="Main", branch="main", git_url=url, local_path=local, credential=credential, clear_credential=False, actor="t", ip="127.0.0.1")
        except FormError as exc:
            return "; ".join(exc.errors)
        return "saved"

    other_host = asyncio.run(change("https://evil.example/y.git"))
    assert seen[-1] == (None, True), "the stored token was not carried to the new host (an ambient token would have blocked the move)"
    assert "다른 호스트로 보내지 않습니다" in other_host
    typed = asyncio.run(change("https://new.example/y.git", credential="a-token-for-the-new-host"))
    assert seen[-1] == ("a-token-for-the-new-host", True), "the token typed for the new host is the one that is tried"
    same_host = asyncio.run(change("https://old.example/other.git"))
    assert seen[-1] == ("the-stored-token", True) and "다른 호스트" not in same_host, "the same host keeps its token"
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
        return con.state.box.decrypt(enc) if enc else None

    async def change(url: str, credential: str | None = None) -> None:
        await admin.update_source("main", name="Main", branch="main", git_url=url, local_path=local, credential=credential, clear_credential=False, actor="t", ip="127.0.0.1")

    asyncio.run(change("https://old.example/other.git"))
    assert stored() == "the-stored-token", "the same host keeps its token"
    asyncio.run(change("https://new.example/y.git"))
    assert stored() is None, "a different host: the old token is GONE from the database, not just ignored in memory"
    asyncio.run(change("https://third.example/z.git", credential="a-token-for-the-third-host"))
    assert stored() == "a-token-for-the-third-host", "a token typed for the new host is the one that is kept"


def test_a_token_from_the_environment_does_not_follow_a_vault_to_another_host_unless_that_host_is_listed(tmp_path, monkeypatch):
    """An environment or secret-file token is provisioned for the host the vault has today and carries no host of its
    own: moving the vault must not hand it to a new address (restart-proof: nothing is stored, the move is refused)."""
    from sqlalchemy import select

    from obsidian_share.admin.forms import FormError

    con = Console(tmp_path)
    con.create("main")
    with con.state.sessions() as session:
        row = session.scalar(select(Vault).where(Vault.slug == "main"))
        row.git_url = "https://old.example/x.git"
        session.commit()
    admin = VaultAdmin(con.state)
    local = Path(con.rows()[0].local_path)
    monkeypatch.setattr(con.registry, "test_connection", lambda config, url, branch=None, *, ambient=True: (True, "ok"))

    def move(url: str | None) -> str:
        async def run() -> str:
            try:
                await admin.update_source("main", name="Main", branch="main", git_url=url, local_path=local, credential=None, clear_credential=False, actor="t", ip="127.0.0.1")
            except FormError as exc:
                return "; ".join(exc.errors)
            return "saved"

        return asyncio.run(run())

    def url_now() -> str | None:
        with con.state.sessions() as session:
            return session.scalar(select(Vault.git_url).where(Vault.slug == "main"))

    assert move("https://new.example/y.git") == "saved", "premise: with no ambient token the move is allowed"
    assert move("https://old.example/x.git") == "saved"
    con.registry._env = {"GIT_PAT_MAIN": "an-environment-token"}
    refused = move("https://evil.example/y.git")
    assert "GIT_PAT_ALLOWED_HOSTS" in refused and url_now() == "https://old.example/x.git", "refused, and nothing changed"
    assert move("https://old.example/other.git") == "saved", "the same host is not a move"
    # two saves instead of one: clear the address, then enter another host. The token was provisioned for old.example.
    assert move(None) == "saved" and url_now() is None, "clearing the address sends nothing anywhere"
    assert "GIT_PAT_ALLOWED_HOSTS" in move("https://evil.example/y.git") and url_now() is None, "and entering a host afterwards is still a move"
    assert "GIT_PAT_ALLOWED_HOSTS" in move("https://old.example/x.git"), "without an address nothing says which host the token was for: list it"
    con.registry._env = {"GIT_PAT_MAIN": "an-environment-token", "GIT_PAT_ALLOWED_HOSTS": "Trusted.Example"}
    assert move("https://trusted.example/z.git") == "saved", "a host the operator listed may receive it (case-insensitive)"
    con.registry._env = {}
    assert move("https://anywhere.example/z.git") == "saved", "no token, nothing to protect"


def test_a_secret_file_token_is_held_back_the_same_way(tmp_path):
    from obsidian_share.vault.registry import VaultConfig  # noqa: F401 - the config type the helper takes

    con = Console(tmp_path)
    con.create("main")
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "git_pat_main").write_text("a-secret-file-token\n", encoding="utf-8")
    con.registry._secrets_dir = secrets
    config = con.registry.get("main").config
    assert con.registry.ambient_token_blocks_host(config, "elsewhere.example") is True
    assert con.registry.ambient_token_blocks_host(config, None) is False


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
    """The guard lets an environment token follow the vault only to a host the operator listed. That is exactly the
    token a private repository needs for its connection test: it must not be switched off there. (The connection test
    is replaced, but by one that resolves the credential the way the real one does, so what it is handed is checked.)"""
    con = Console(tmp_path)
    con.create("main")  # no address at all
    admin = VaultAdmin(con.state)
    local = Path(con.rows()[0].local_path)
    con.registry._env = {"GIT_PAT_MAIN": "an-environment-token", "GIT_PAT_ALLOWED_HOSTS": "private.example"}
    tried: list[str | None] = []

    def resolving_test(config, url, branch=None, *, ambient=True):
        auth = con.registry.auth_for(config, url, ambient=ambient)
        tried.append(auth.credential.token if auth else None)
        return (auth is not None, "ok" if auth else "접근 권한이 없습니다")

    monkeypatch.setattr(con.registry, "test_connection", resolving_test)
    asyncio.run(admin.update_source("main", name="Main", branch="main", git_url="https://private.example/x.git", local_path=local, credential=None, clear_credential=False, actor="t", ip="127.0.0.1"))
    assert tried == ["an-environment-token"], "the private repository was tested with the token provisioned for it"
    assert con.rows()[0].git_url == "https://private.example/x.git"
