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
