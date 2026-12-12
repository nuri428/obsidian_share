"""GitRepo against real repositories: preflight, scoped commits, ff-only pull, push, locks."""

import threading
import time
from pathlib import Path

import pytest

from obsidian_share.sync.gitcmd import GitError, GitRunner
from obsidian_share.sync.repo import (
    GitRepo,
    Identity,
    RepoStateError,
    classify_push_error,
)
from obsidian_share.vault.paths import PathError
from tests.integration.gitfixtures import IDENT, clone, commit_push, head, make_origin, make_runner


@pytest.fixture
def runner(tmp_path: Path) -> GitRunner:
    return make_runner(tmp_path)


@pytest.fixture
def origin(tmp_path: Path, runner: GitRunner) -> Path:
    return make_origin(tmp_path, runner)


@pytest.fixture
def server(tmp_path: Path, runner: GitRunner, origin: Path) -> GitRepo:
    path = clone(tmp_path, runner, origin, "server")
    return GitRepo(runner, path, branch="main", sleep=lambda _s: None)


@pytest.fixture
def plugin(tmp_path: Path, runner: GitRunner, origin: Path) -> Path:
    """A second clone standing in for the Obsidian Git plugin / another device."""
    return clone(tmp_path, runner, origin, "plugin")


# --- preflight ----------------------------------------------------------------------------
def codes(repo: GitRepo) -> set[str]:
    return {p.code for p in repo.preflight().problems}


def test_preflight_ok_on_clean_clone(server):
    state = server.preflight()
    assert state.ok and state.branch == "main" and state.head and state.remote_url


def test_preflight_detects_detached_head(server, runner):
    runner.run(server.path, "checkout", "-q", "--detach", "HEAD")
    assert "detached" in codes(server)


def test_preflight_detects_wrong_branch(tmp_path, runner, origin):
    path = clone(tmp_path, runner, origin, "other")
    runner.run(path, "checkout", "-q", "-b", "feature")
    assert "wrong_branch" in codes(GitRepo(runner, path, branch="main"))


def test_preflight_detects_in_progress_operations_and_locks(server):
    git_dir = server.path / ".git"
    for marker, kind in (("rebase-merge", "dir"), ("MERGE_HEAD", "file"), ("CHERRY_PICK_HEAD", "file")):
        target = git_dir / marker
        target.mkdir() if kind == "dir" else target.write_text("x")
        assert "in_progress" in codes(server), marker
        target.rmdir() if kind == "dir" else target.unlink()
    (git_dir / "index.lock").write_text("")
    assert "locked" in codes(server)


def test_preflight_rejects_gitdir_pointer_and_missing_repo(tmp_path, runner):
    pointer = tmp_path / "pointer"
    pointer.mkdir()
    (pointer / ".git").write_text("gitdir: /somewhere/else\n")
    assert "gitdir_file" in codes(GitRepo(runner, pointer))
    plain = tmp_path / "plain"
    plain.mkdir()
    assert "no_git_dir" in codes(GitRepo(runner, plain))


def test_preflight_detects_unborn_branch(tmp_path, runner):
    path = tmp_path / "fresh"
    path.mkdir()
    runner.run(path, "init", "-q")
    runner.run(path, "symbolic-ref", "HEAD", "refs/heads/main")
    assert "unborn" in codes(GitRepo(runner, path, branch="main"))


def test_ensure_writable_raises_with_all_problems(server, runner):
    runner.run(server.path, "checkout", "-q", "--detach", "HEAD")
    with pytest.raises(RepoStateError) as info:
        server.ensure_writable()
    assert "detached" in {p.code for p in info.value.problems}


def test_ensure_writable_tolerates_a_transient_lock(server):
    (server.path / ".git" / "index.lock").write_text("")
    server.ensure_writable()  # the lock is retried by the commit itself, not a hard stop


# --- commit_paths ---------------------------------------------------------------------------
def test_commit_new_modified_and_deleted_paths(server, runner):
    (server.path / "n.md").write_text("new\n")
    sha = server.commit_paths(["n.md"], "add n", author=Identity("claude", "claude@x.example"))
    assert sha == head(runner, server.path)
    (server.path / "a.md").write_text("changed\n")
    assert server.commit_paths(["a.md"], "edit a")
    (server.path / "n.md").unlink()
    assert server.commit_paths(["n.md"], "delete n")
    names = runner.run(server.path, "ls-files").stdout.split()
    assert "n.md" not in names and "a.md" in names


def test_commit_only_takes_the_requested_paths_and_leaves_user_staging_alone(server, runner):
    (server.path / "mine.md").write_text("user is still working on this\n")
    runner.run(server.path, "add", "--", "mine.md")  # staged by the user / Obsidian Git
    (server.path / "mcp.md").write_text("from MCP\n")
    server.commit_paths(["mcp.md"], "mcp write")
    committed = runner.run(server.path, "show", "--name-only", "--format=", "HEAD").stdout.split()
    assert committed == ["mcp.md"]
    staged = runner.run(server.path, "diff", "--cached", "--name-only").stdout.split()
    assert staged == ["mine.md"]
    assert (server.path / "mine.md").read_text() == "user is still working on this\n"


def test_commit_returns_none_when_nothing_changed(server, runner):
    before = head(runner, server.path)
    assert server.commit_paths(["a.md"], "noop") is None
    assert head(runner, server.path) == before


def test_commit_author_is_sanitised(server, runner):
    (server.path / "n.md").write_text("x\n")
    evil = Identity.sanitized("evil\nname <x@y>\x00", "bad\nmail")
    server.commit_paths(["n.md"], "msg", author=evil)
    author = runner.run(server.path, "log", "-1", "--format=%an|%ae").stdout.strip()
    name, email = author.split("|")
    assert "\n" not in name and "<" not in name and ">" not in name and "evil" in name
    assert email == "obsidian-share@localhost"
    assert Identity.sanitized("", "").name == "obsidian-share"
    assert Identity.sanitized("a" * 500, "ok@example.com").name == "a" * 64


@pytest.mark.parametrize("bad", [".git/config", "../x.md", "/etc/passwd", ".GIT/x.md", ""])
def test_commit_rejects_unsafe_paths(server, bad):
    with pytest.raises(PathError):
        server.commit_paths([bad], "x")


def test_commit_treats_pathspec_magic_literally(server, runner):
    (server.path / "b.md").write_text("b\n")
    (server.path / "c.md").write_text("c\n")
    before = head(runner, server.path)
    with pytest.raises(GitError):
        server.commit_paths([":(glob)*.md"], "sneaky")
    with pytest.raises(GitError):
        server.commit_paths([":(top)b.md", "*"], "sneaky")
    assert head(runner, server.path) == before
    assert runner.run(server.path, "diff", "--cached", "--name-only").stdout.strip() == ""


def test_commit_path_starting_with_dash_is_a_path_not_an_option(server, runner):
    (server.path / "-rf.md").write_text("x\n")
    assert server.commit_paths(["-rf.md"], "dash file")
    assert "-rf.md" in runner.run(server.path, "ls-files").stdout.split()


def test_commit_refuses_when_repo_state_is_bad(server, runner):
    runner.run(server.path, "checkout", "-q", "--detach", "HEAD")
    (server.path / "n.md").write_text("x\n")
    with pytest.raises(RepoStateError):
        server.commit_paths(["n.md"], "x")


def test_commit_retries_a_transient_index_lock_but_never_deletes_it(tmp_path, runner, origin):
    path = clone(tmp_path, runner, origin, "locked")
    repo = GitRepo(runner, path, branch="main", sleep=time.sleep, lock_retries=6, lock_backoff=0.1)
    lock = path / ".git" / "index.lock"
    lock.write_text("")
    (path / "n.md").write_text("x\n")
    threading.Timer(0.25, lock.unlink).start()
    assert repo.commit_paths(["n.md"], "after lock") is not None


def test_commit_gives_up_on_a_stuck_lock_and_leaves_it_alone(server):
    lock = server.path / ".git" / "index.lock"
    lock.write_text("held by someone else")
    (server.path / "n.md").write_text("x\n")
    with pytest.raises(GitError) as info:
        server.commit_paths(["n.md"], "blocked")
    assert "lock" in (info.value.detail + info.value.public_message).lower()
    assert lock.exists() and lock.read_text() == "held by someone else"


# --- pull -----------------------------------------------------------------------------------
def test_pull_up_to_date(server):
    result = server.pull()
    assert result.status == "up_to_date" and result.changed == () and result.removed == ()


def test_pull_fast_forward_reports_changed_and_removed(server, plugin, runner):
    commit_push(runner, plugin, "한글 노트.md", "hi\n")
    runner.run(plugin, "rm", "-q", "--", "a.md")
    runner.run(plugin, *IDENT, "commit", "-qm", "rm a", "--no-verify")
    runner.run(plugin, "push", "-q", "origin", "main")
    result = server.pull()
    assert result.status == "fast_forwarded"
    assert "한글 노트.md" in result.changed and result.removed == ("a.md",)
    assert not (server.path / "a.md").exists() and (server.path / "한글 노트.md").exists()
    assert result.new_head == head(runner, server.path) != result.old_head


def test_pull_never_autostashes_and_blocks_on_overlapping_local_edit(server, plugin, runner):
    commit_push(runner, plugin, "a.md", "remote change\n")
    (server.path / "a.md").write_text("my unsaved edit\n")
    result = server.pull()
    assert result.status == "blocked_dirty"
    assert (server.path / "a.md").read_text() == "my unsaved edit\n"
    assert runner.run(server.path, "stash", "list").stdout.strip() == ""
    assert "<<<<<<<" not in (server.path / "a.md").read_text()


def test_pull_allows_unrelated_local_edits(server, plugin, runner):
    commit_push(runner, plugin, "other.md", "remote\n")
    (server.path / "a.md").write_text("local only edit\n")
    result = server.pull()
    assert result.status == "fast_forwarded"
    assert (server.path / "a.md").read_text() == "local only edit\n"


def test_pull_rebases_unpushed_local_commits_when_tree_is_clean(server, plugin, runner):
    (server.path / "mine.md").write_text("mine\n")
    server.commit_paths(["mine.md"], "local")
    commit_push(runner, plugin, "theirs.md", "theirs\n")
    result = server.pull()
    assert result.status == "rebased"
    assert (server.path / "mine.md").exists() and (server.path / "theirs.md").exists()
    assert server.ahead_behind() == (1, 0)


def test_pull_skips_divergence_when_tree_is_dirty(server, plugin, runner):
    (server.path / "mine.md").write_text("mine\n")
    server.commit_paths(["mine.md"], "local")
    commit_push(runner, plugin, "theirs.md", "theirs\n")
    (server.path / "a.md").write_text("dirty\n")
    before = head(runner, server.path)
    result = server.pull()
    assert result.status == "diverged_dirty"
    assert head(runner, server.path) == before and not (server.path / "theirs.md").exists()


def test_pull_conflicting_rebase_is_aborted_and_state_restored(server, plugin, runner):
    (server.path / "a.md").write_text("server version\n")
    server.commit_paths(["a.md"], "server edit")
    commit_push(runner, plugin, "a.md", "plugin version\n")
    before = head(runner, server.path)
    result = server.pull()
    assert result.status == "conflict"
    assert head(runner, server.path) == before
    assert (server.path / "a.md").read_text() == "server version\n"
    assert not (server.path / ".git" / "rebase-merge").exists()
    assert not (server.path / ".git" / "rebase-apply").exists()
    assert server.preflight().ok


def test_pull_blocked_when_repo_state_is_bad(server, runner):
    runner.run(server.path, "checkout", "-q", "--detach", "HEAD")
    result = server.pull()
    assert result.status == "blocked" and result.problems


# --- push -----------------------------------------------------------------------------------
def test_push_success_and_unpushed_count(server, runner, origin):
    (server.path / "n.md").write_text("x\n")
    server.commit_paths(["n.md"], "to push")
    assert server.unpushed() == 1
    assert server.push().status == "pushed"
    assert server.unpushed() == 0
    assert runner.run(origin, "rev-parse", "main").stdout.strip() == head(runner, server.path)


def test_push_rejected_when_remote_moved_then_recovers_after_pull(server, plugin, runner):
    (server.path / "mine.md").write_text("mine\n")
    server.commit_paths(["mine.md"], "mine")
    commit_push(runner, plugin, "theirs.md", "theirs\n")  # the plugin got there first
    assert server.push().status == "rejected"
    assert server.pull().status == "rebased"
    assert server.push().status == "pushed"


@pytest.mark.parametrize(
    "stderr,expected",
    [
        (" ! [rejected]        main -> main (non-fast-forward)\nerror: failed to push some refs", "rejected"),
        (" ! [rejected] main -> main (fetch first)", "rejected"),
        ("fatal: Authentication failed for 'https://github.com/x/y.git/'", "auth"),
        ("fatal: could not read Username for 'https://github.com': terminal prompts disabled", "auth"),
        ("git@github.com: Permission denied (publickey).", "auth"),
        ("remote: Permission to x/y.git denied to z.\nfatal: unable to access: The requested URL returned error: 403", "auth"),
        ("fatal: unable to access 'https://x/': Could not resolve host: x", "error"),
        ("", "error"),
    ],
)
def test_classify_push_error(stderr, expected):
    assert classify_push_error(stderr) == expected


# --- the plugin and the server editing at the same time -------------------------------------------
def test_concurrent_plugin_and_server_commits_converge(server, plugin, runner, origin):
    for i in range(3):
        (server.path / f"s{i}.md").write_text(f"server {i}\n")
        server.commit_paths([f"s{i}.md"], f"server {i}")
        commit_push(runner, plugin, f"p{i}.md", f"plugin {i}\n")
        for _attempt in range(3):
            if server.push().status == "pushed":
                break
            assert server.pull().status in {"rebased", "fast_forwarded", "up_to_date"}
        else:
            pytest.fail("server could not push after retries")
    final = set(runner.run(origin, "ls-tree", "-r", "--name-only", "main").stdout.split())
    assert {f"s{i}.md" for i in range(3)} | {f"p{i}.md" for i in range(3)} <= final


# --- hostile configuration inside an adopted repo -------------------------------------------------
def test_hostile_repo_config_never_executes_during_commit_pull_push(tmp_path, server, plugin, runner):
    marker = tmp_path / "PWNED"
    hooks = server.path / ".git" / "hooks"
    for name in ("pre-commit", "post-commit", "pre-push", "post-merge", "post-rewrite", "post-checkout", "reference-transaction"):
        hook = hooks / name
        hook.write_text(f"#!/bin/sh\ntouch '{marker}-{name}'\n")
        hook.chmod(0o755)
    fsmon = server.path / "fsmon.sh"
    fsmon.write_text(f"#!/bin/sh\ntouch '{marker}-fsmonitor'\n")
    fsmon.chmod(0o755)
    config = server.path / ".git" / "config"
    config.write_text(config.read_text() + f"[core]\n\tfsmonitor = {fsmon}\n\tsshCommand = touch {marker}-ssh\n")
    (server.path / "n.md").write_text("x\n")
    server.commit_paths(["n.md"], "hostile")
    commit_push(runner, plugin, "p.md", "p\n")
    server.pull()
    server.push()
    assert sorted(p.name for p in tmp_path.glob("PWNED*")) == []


HOSTILE_EXEC_CONFIG = [
    '[filter "evil"]\n\tclean = sh -c "touch {marker}-clean; cat"\n',
    '[filter "evil"]\n\tsmudge = sh -c "touch {marker}-smudge; cat"\n',
    '[merge "evil"]\n\tdriver = sh -c "touch {marker}-merge"\n',
    '[diff "evil"]\n\ttextconv = sh -c "touch {marker}-textconv; cat"\n',
]


@pytest.mark.parametrize("snippet", HOSTILE_EXEC_CONFIG)
def test_attribute_filters_and_drivers_in_repo_config_block_all_operations(tmp_path, server, plugin, runner, snippet):
    """`filter.<any name>.clean` runs on `git add` for files matching .gitattributes. The name is
    arbitrary so it cannot be overridden with -c: the repo must be refused instead."""
    marker = tmp_path / "PWNED"
    config = server.path / ".git" / "config"
    config.write_text(config.read_text() + snippet.format(marker=marker))
    (server.path / ".gitattributes").write_text("*.md filter=evil merge=evil diff=evil\n")
    (server.path / "n.md").write_text("x\n")
    assert "hostile_config" in codes(server)
    with pytest.raises(RepoStateError) as info:
        server.commit_paths(["n.md"], "hostile")
    assert "hostile_config" in {p.code for p in info.value.problems}
    commit_push(runner, plugin, "p.md", "p\n")
    assert server.pull().status == "blocked"
    assert server.push().status == "blocked"
    assert sorted(p.name for p in tmp_path.glob("PWNED*")) == []


def test_config_added_after_adoption_is_caught_on_the_next_operation(tmp_path, server):
    (server.path / "n.md").write_text("x\n")
    assert server.commit_paths(["n.md"], "fine") is not None
    config = server.path / ".git" / "config"
    config.write_text(config.read_text() + '[filter "late"]\n\tclean = touch ' + str(tmp_path / "PWNED") + "\n")
    (server.path / "m.md").write_text("y\n")
    with pytest.raises(RepoStateError):
        server.commit_paths(["m.md"], "too late")
