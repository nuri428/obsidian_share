"""Creating, running and migrating vaults of the two kinds (stage 12, step 2/3)."""

import sqlite3
from pathlib import Path

import pytest
from alembic import command

from obsidian_share.db.migrate import _config, upgrade
from tests.integration.gitfixtures import clone, make_origin, make_runner
from tests.integration.test_admin_vaults import Console
from tests.integration.test_mcp_server import Harness

WIKI = {"kind": "llm_wiki", "wiki_dir": "wiki", "private_tags": "private, internal"}


@pytest.fixture
def con(tmp_path) -> Console:
    return Console(tmp_path)


def wiki_files() -> dict[str, str]:
    return {
        "wiki/a.md": "# Public page\ntext\n",
        "wiki/sub/deep.md": "# Deep public page\n",
        "wiki/secret.md": "---\ntags: [internal]\n---\n# Secret inside the wiki\n",
        "wiki/inline.md": "# Inline\nnote #private here\n",
        "notes/b.md": "# Outside the wiki\n",
        "raw/source.md": "# A source\n",
    }


# --- migration -------------------------------------------------------------------------------------------------------
def test_existing_vaults_become_obsidian_vaults_with_no_other_change(tmp_path):
    url = f"sqlite:///{tmp_path / 'old.db'}"
    command.upgrade(_config(url), "0003")
    with sqlite3.connect(tmp_path / "old.db") as db:
        columns = [row[1] for row in db.execute("PRAGMA table_info(vaults)")]
        assert "kind" not in columns and "wiki_dir" not in columns, "this is the schema BEFORE the migration"
        overrides = {
            "id": "1", "slug": "old", "name": "Old", "source_type": "local", "local_path": "/v", "created_at": "2026-01-01 00:00:00",
            "updated_at": "2026-01-01 00:00:00", "default_policy": "opt_in", "include_globs": "[]", "frontmatter_keys": '["publish"]',
            "public_tags": '["public"]', "private_tags": '["private"]', "exclude_globs": "[]", "sync_owner": "server",
        }
        values = {}
        for _cid, name, kind, not_null, default, _pk in db.execute("PRAGMA table_info(vaults)"):
            if name in overrides:
                values[name] = overrides[name]
            elif not_null and default is None:  # the ORM supplies these in real use; an old-schema row needs them by hand
                values[name] = {"BOOLEAN": 1, "INTEGER": 1, "FLOAT": 1.0}.get(kind.split("(")[0].upper(), "x")
        db.execute(f"INSERT INTO vaults ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", list(values.values()))
    upgrade(url)
    with sqlite3.connect(tmp_path / "old.db") as db:
        assert db.execute("SELECT slug, kind, wiki_dir, default_policy, include_globs FROM vaults").fetchall() == [("old", "obsidian", "wiki", "opt_in", "[]")]
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE vaults SET kind = 'bogus'")


# --- creating -----------------------------------------------------------------------------------------------------------
def test_an_obsidian_vault_is_created_exactly_as_before(con):
    assert con.create("main").status_code == 303
    row = con.rows()[0]
    assert (row.kind, row.default_policy, row.include_globs, row.public_tags, row.private_tags) == ("obsidian", "opt_in", [], ["public", "publish"], ["private", "draft"])
    assert con.registry.get("main").config.kind == "obsidian"
    assert "Obsidian 볼트" in con.admin.get("/admin/vaults/main").text


def test_an_llm_wiki_gets_its_defaults_and_the_chosen_private_tags(con):
    assert con.create("kb", **WIKI).status_code == 303
    row = con.rows()[0]
    assert (row.kind, row.wiki_dir, row.default_policy) == ("llm_wiki", "wiki", "opt_in")
    assert (row.include_globs, row.public_tags, row.private_tags) == (["wiki/**"], [], ["private", "internal"])
    config = con.registry.get("kb").config
    assert (config.kind, config.wiki_dir, config.rules.include_globs, config.rules.private_tags) == ("llm_wiki", "wiki", ("wiki/**",), ("private", "internal"))
    page = con.admin.get("/admin/vaults/kb").text
    assert "LLM 위키" in page and "wiki/" in page and "internal" in page


def test_the_public_website_publishes_only_the_wiki_folder_and_honours_the_private_tags(tmp_path):
    con = Console(tmp_path)
    path = con.make_vault_dir("kb", wiki_files())
    assert con.create("kb", path=path, **WIKI).status_code == 303
    anon = con.client()
    assert anon.get("/n/wiki/a").status_code == 200 and anon.get("/n/wiki/sub/deep").status_code == 200
    for hidden in ("/n/wiki/secret", "/n/wiki/inline", "/n/notes/b", "/n/raw/source"):
        assert anon.get(hidden).status_code == 404, hidden
    ids = {n["id"] for n in anon.get("/api/graph").json()["nodes"]}
    assert ids == {"wiki/a.md", "wiki/sub/deep.md"}
    assert "Secret" not in anon.get("/api/search", params={"q": "secret"}).text


def test_a_custom_wiki_folder_and_private_tag_apply(tmp_path):
    con = Console(tmp_path)
    path = con.make_vault_dir("kb", {"지식/한글.md": "# 한글\n", "지식/숨김.md": "# 숨김\n#비공개\n", "wiki/x.md": "# x\n"})
    assert con.create("kb", path=path, kind="llm_wiki", wiki_dir="지식", private_tags="비공개").status_code == 303
    anon = con.client()
    assert anon.get("/n/지식/한글").status_code == 200
    assert anon.get("/n/지식/숨김").status_code == 404 and anon.get("/n/wiki/x").status_code == 404


@pytest.mark.parametrize(
    "bad,needle",
    [({"kind": "bogus"}, "종류"), ({"wiki_dir": "../etc"}, "위키 폴더"), ({"wiki_dir": ".git"}, "위키 폴더"), ({"wiki_dir": "/abs"}, "위키 폴더"),
     ({"private_tags": "bad tag"}, "비공개 태그"), ({"private_tags": ""}, "비공개 태그")],
)
def test_invalid_kind_folder_or_tags_create_nothing(con, bad, needle):
    res = con.create("kb", **{**WIKI, **bad})
    assert res.status_code == 400 and needle in res.text
    assert con.rows() == [] and con.registry.get("kb") is None


# --- the starter template -------------------------------------------------------------------------------------------------
def git_vault(tmp_path: Path, name: str = "kb", files: dict[str, str] | None = None) -> Path:
    """A writable (git) vault under the allowed root; empty of notes unless ``files`` says otherwise."""
    runner = make_runner(tmp_path)
    base = tmp_path / f"origin-{name}"
    base.mkdir()
    origin = make_origin(base, runner, files if files is not None else {".gitkeep": ""})
    return clone(tmp_path, runner, origin, f"vaults/{name}")


def empty_git_vault(tmp_path: Path, name: str = "kb") -> Path:
    return git_vault(tmp_path, name)


def test_the_scaffold_is_committed_into_an_empty_vault_and_only_the_wiki_files_are_public(tmp_path):
    con = Console(tmp_path)
    path = empty_git_vault(tmp_path)
    res = con.create("kb", path=path, scaffold="on", **WIKI)
    assert res.status_code == 303 and "notice=created_scaffolded" in res.headers["location"]
    runner = make_runner(tmp_path)
    assert runner.run(path, "log", "-1", "--format=%s").stdout.strip() == "chore: scaffold LLM wiki"
    assert set(runner.run(path, "show", "--name-only", "--format=", "HEAD").stdout.split()) == {"wiki/index.md", "wiki/log.md", "SCHEMA.md", "raw/README.md"}
    anon = con.client()
    assert anon.get("/n/wiki/index").status_code == 200 and anon.get("/n/wiki/log").status_code == 200
    assert anon.get("/n/SCHEMA").status_code == 404 and anon.get("/n/raw/README").status_code == 404
    assert "internal" in (path / "SCHEMA.md").read_text(encoding="utf-8"), "the schema names the configured private tags"


def test_the_scaffold_never_touches_a_vault_that_already_has_notes(tmp_path):
    con = Console(tmp_path)
    path = git_vault(tmp_path, "kb", {"existing.md": "# mine\n"})
    res = con.create("kb", path=path, scaffold="on", **WIKI)
    assert res.status_code == 303 and "notice=created_scaffold_skipped_not_empty" in res.headers["location"]
    assert sorted(p.name for p in path.rglob("*.md")) == ["existing.md"]


def test_the_scaffold_is_skipped_for_a_vault_the_server_may_not_modify(tmp_path):
    con = Console(tmp_path)
    path = con.vaults_root / "kb"
    path.mkdir()  # a plain directory: not a git repository, so read-only
    res = con.create("kb", path=path, scaffold="on", **WIKI)
    assert res.status_code == 303 and "notice=created_scaffold_skipped_read_only" in res.headers["location"]
    assert list(path.rglob("*.md")) == []


def test_no_scaffold_unless_asked_and_never_for_obsidian_vaults(tmp_path):
    con = Console(tmp_path)
    path = empty_git_vault(tmp_path, "a")
    assert con.create("a", path=path, **WIKI).status_code == 303
    assert list(path.rglob("*.md")) == []
    other = empty_git_vault(tmp_path, "b")
    res = con.create("b", path=other, scaffold="on")  # obsidian kind: the flag is meaningless
    assert res.status_code == 303 and "scaffold" not in res.headers["location"]
    assert list(other.rglob("*.md")) == []


# --- MCP ---------------------------------------------------------------------------------------------------------------------
def test_mcp_tells_the_agent_which_kind_of_vault_it_is_talking_to(tmp_path):
    h = Harness(tmp_path)
    with h.client:
        h.con.create("kb", path=h.con.make_vault_dir("kb"), **WIKI)
        t = h.token(scopes=("read",), vaults=("main", "kb"))
        vaults = {v["slug"]: v for v in h.ok(t, "obsidian_list_vaults")["vaults"]}
        assert (vaults["main"]["kind"], vaults["kb"]["kind"], vaults["kb"]["wiki_dir"]) == ("obsidian", "llm_wiki", "wiki")
        assert h.ok(t, "obsidian_vault_status", vault="kb")["kind"] == "llm_wiki"
        assert h.ok(t, "obsidian_vault_status", vault="main")["kind"] == "obsidian"


# --- surviving a restart --------------------------------------------------------------------------------------------------------
def test_kind_folder_and_rules_survive_a_server_restart(tmp_path):
    """Right after creation the runtime keeps the config it was built from; only a restart reads it back from the
    database. A mapping bug there would silently turn every LLM wiki into an Obsidian vault at the next deploy."""
    from obsidian_share.app_factory import create_production_app

    con = Console(tmp_path)
    path = con.make_vault_dir("kb", wiki_files())
    assert con.create("kb", path=path, kind="llm_wiki", wiki_dir="wiki", private_tags="private, internal").status_code == 303
    assert con.create("plain", path=con.make_vault_dir("plain")).status_code == 303
    custom = con.make_vault_dir("custom", {"지식/위키/index.md": "# I\n", "지식/위키/a.md": "# A\n", "wiki/not-here.md": "---\npublish: true\n---\n# N\n"})
    assert con.create("custom", path=custom, kind="llm_wiki", wiki_dir="지식/위키", private_tags="private").status_code == 303

    restarted = create_production_app(con.settings, runner_factory=lambda _slug: make_runner(tmp_path), url_validator=lambda url: url, env={})
    registry = restarted.state.admin.registry
    wiki, plain = registry.get("kb").config, registry.get("plain").config
    assert (wiki.kind, wiki.wiki_dir, wiki.rules.include_globs, wiki.rules.private_tags, wiki.rules.public_tags) == ("llm_wiki", "wiki", ("wiki/**",), ("private", "internal"), ())
    assert (plain.kind, plain.rules.include_globs, plain.rules.scope) == ("obsidian", (), "")
    assert wiki.rules.scope == "wiki/", "the publication boundary is rebuilt from kind and folder, not stored"
    other = registry.get("custom")
    assert (other.config.wiki_dir, other.config.rules.scope, other.config.rules.include_globs) == ("지식/위키", "지식/위키/", ("지식/위키/**",))
    snap = other.index.snapshot()
    assert {p for p in snap.paths() if snap.get(p).visibility.public} == {"지식/위키/index.md", "지식/위키/a.md"}, "the default folder is NOT public in a vault with another folder"
    snapshot = registry.get("kb").index.snapshot()
    assert {p for p in snapshot.paths() if snapshot.get(p).visibility.public} == {"wiki/a.md", "wiki/sub/deep.md"}


def test_a_scaffold_never_overwrites_a_path_the_index_skipped(tmp_path):
    """The index sees no notes, but SCHEMA.md exists (here a symlink, which the indexer ignores)."""
    con = Console(tmp_path)
    path = empty_git_vault(tmp_path)
    secret = tmp_path / "outside-secret.txt"
    secret.write_text("do not touch", encoding="utf-8")
    (path / "SCHEMA.md").symlink_to(secret)
    res = con.create("kb", path=path, scaffold="on", **WIKI)
    assert res.status_code == 303 and "notice=created_scaffold_skipped_not_empty" in res.headers["location"]
    assert secret.read_text(encoding="utf-8") == "do not touch" and not (path / "wiki").exists()


def test_a_failed_scaffold_commit_leaves_the_work_tree_and_the_git_index_as_they_were(tmp_path, monkeypatch):
    from obsidian_share.sync.gitcmd import GitError
    from obsidian_share.sync.repo import GitRepo

    def add_then_fail(self, paths, message, *, author=None):
        self._git("add", "--", *paths)  # the real first half of a commit: it leaves the files staged
        raise GitError("commit", "simulated failure after staging")

    monkeypatch.setattr(GitRepo, "commit_paths", add_then_fail)
    con = Console(tmp_path)
    path = empty_git_vault(tmp_path)
    res = con.create("kb", path=path, scaffold="on", **WIKI)
    assert res.status_code == 303 and "notice=created_scaffold_failed" in res.headers["location"]
    runner = make_runner(tmp_path)
    assert runner.run(path, "status", "--porcelain").stdout.strip() == "", "nothing staged, nothing untracked"
    assert not (path / "wiki").exists() and not (path / "raw").exists() and not (path / "SCHEMA.md").exists(), "files and the folders it created are gone"
    assert (path / ".gitkeep").exists(), "what was there before is untouched"


def test_a_file_that_appears_while_the_scaffold_is_being_written_is_not_overwritten(tmp_path, monkeypatch):
    from obsidian_share.vault.runtime import VaultRuntime

    real = VaultRuntime.commit

    def racing(self, paths, message, **kwargs):
        (self.root / "SCHEMA.md").write_text("USER DATA", encoding="utf-8")  # appears between the check and the write
        return real(self, paths, message, **kwargs)

    monkeypatch.setattr(VaultRuntime, "commit", racing)
    con = Console(tmp_path)
    path = empty_git_vault(tmp_path)
    res = con.create("kb", path=path, scaffold="on", **WIKI)
    assert res.status_code == 303 and "notice=created_scaffold_skipped_not_empty" in res.headers["location"]
    assert (path / "SCHEMA.md").read_text(encoding="utf-8") == "USER DATA", "never overwritten, never deleted by a rollback"
    assert not (path / "wiki").exists() and not (path / "raw").exists()


def test_a_scaffold_write_that_fails_halfway_leaves_no_files_and_no_folders(tmp_path, monkeypatch):
    from obsidian_share.admin import vault_admin

    real = vault_admin.atomic_write
    calls = {"n": 0}

    def fail_on_the_second(root, rel, data):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full (simulated)")
        return real(root, rel, data)

    monkeypatch.setattr(vault_admin, "atomic_write", fail_on_the_second)
    con = Console(tmp_path)
    path = empty_git_vault(tmp_path)
    res = con.create("kb", path=path, scaffold="on", **WIKI)
    assert res.status_code == 303 and "notice=created_scaffold_failed" in res.headers["location"]
    assert make_runner(tmp_path).run(path, "status", "--porcelain").stdout.strip() == ""
    assert not any((path / d).exists() for d in ("wiki", "raw", "SCHEMA.md")), "the first file and its folder are gone too"


# --- a brand-new repository (0.1.0 acceptance review) ---------------------------------------------------------------------------------
def fresh_repo(tmp_path: Path, name: str = "fresh", *, remote_history: bool = False) -> Path:
    """A repository with NO commit yet, wired to a bare origin (which has history when asked)."""
    import subprocess

    bare = tmp_path / f"{name}-origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "-C", str(bare), "symbolic-ref", "HEAD", "refs/heads/main"], check=True)
    if remote_history:
        seed = tmp_path / f"{name}-seed"
        subprocess.run(["git", "init", "-q", str(seed)], check=True)
        subprocess.run(["git", "-C", str(seed), "symbolic-ref", "HEAD", "refs/heads/main"], check=True)
        (seed / "kept.md").write_text("# kept\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
        subprocess.run(["git", "-C", str(seed), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "history", "--no-verify"], check=True)
        subprocess.run(["git", "-C", str(seed), "push", "-q", str(bare), "main"], check=True)
    work = tmp_path / "vaults" / name
    work.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    subprocess.run(["git", "-C", str(work), "symbolic-ref", "HEAD", "refs/heads/main"], check=True)
    subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(bare)], check=True)
    return work


def test_a_vault_can_be_created_from_a_repository_without_any_commit_and_gets_its_starter_template(tmp_path):
    tmp_path = tmp_path.resolve()
    con = Console(tmp_path)
    work = fresh_repo(tmp_path)
    res = con.create("fresh", path=work, scaffold="on", **WIKI)
    assert res.status_code == 303 and "notice=created_scaffolded" in res.headers["location"], res.headers.get("location")
    assert make_runner(tmp_path).run(work, "log", "-1", "--format=%s").stdout.strip() == "chore: scaffold LLM wiki"


def test_a_repository_without_commits_whose_remote_already_has_history_is_not_given_an_unrelated_root_commit(tmp_path):
    tmp_path = tmp_path.resolve()
    con = Console(tmp_path)
    work = fresh_repo(tmp_path, remote_history=True)
    res = con.create("fresh", path=work, scaffold="on", **WIKI)
    assert res.status_code == 303 and "notice=created_scaffold_skipped_not_empty" in res.headers["location"]
    assert not (work / "wiki").exists() and not (work / "SCHEMA.md").exists()


def test_a_fresh_repository_that_only_has_a_readme_still_gets_the_template(tmp_path):
    con = Console(tmp_path)
    path = git_vault(tmp_path, "readme", files={"README.md": "# A new repository\n"})
    res = con.create("readme", path=path, scaffold="on", **WIKI)
    assert res.status_code == 303 and "notice=created_scaffolded" in res.headers["location"]
    assert (path / "README.md").read_text(encoding="utf-8") == "# A new repository\n", "the README is untouched"
