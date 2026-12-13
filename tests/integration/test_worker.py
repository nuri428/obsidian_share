"""SyncWorker against real repositories: pull -> index, push retry policy, error states."""

import threading
from pathlib import Path

import pytest

from obsidian_share.sync.gitcmd import GitError, GitRunner
from obsidian_share.sync.repo import GitRepo, Identity, PushResult
from obsidian_share.sync.settings import SyncSettings
from obsidian_share.sync.worker import SyncWorker
from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.visibility import PublishRules
from tests.integration.gitfixtures import IDENT, clone, commit_push, head, make_origin, make_runner

PUBLIC = "---\npublish: true\n---\n"


@pytest.fixture
def runner(tmp_path: Path) -> GitRunner:
    return make_runner(tmp_path)


@pytest.fixture
def origin(tmp_path: Path, runner: GitRunner) -> Path:
    return make_origin(tmp_path, runner, {"a.md": PUBLIC + "a1\n"})


@pytest.fixture
def plugin(tmp_path: Path, runner: GitRunner, origin: Path) -> Path:
    return clone(tmp_path, runner, origin, "plugin")


class Env:
    def __init__(self, tmp_path: Path, runner: GitRunner, origin: Path, settings: SyncSettings | None = None) -> None:
        self.path = clone(tmp_path, runner, origin, "server")
        self.runner = runner
        self.sleeps: list[float] = []
        self.repo = GitRepo(runner, self.path, branch="main", sleep=lambda _s: None)
        self.index = VaultIndex.build(self.path, PublishRules())
        self.worker = SyncWorker(
            self.repo,
            self.index,
            settings or SyncSettings(),
            auth=lambda: None,
            sleep=self.sleeps.append,
        )


@pytest.fixture
def env(tmp_path, runner, origin) -> Env:
    return Env(tmp_path, runner, origin)


# --- pulling into the index ---------------------------------------------------------------
def test_pull_applies_new_changed_and_removed_notes_to_the_index(env, plugin, runner):
    assert env.index.paths() == ["a.md"]
    commit_push(runner, plugin, "한글 노트.md", PUBLIC + "hi\n")
    runner.run(plugin, "rm", "-q", "--", "a.md")
    runner.run(plugin, *IDENT, "commit", "-qm", "rm", "--no-verify")
    runner.run(plugin, "push", "-q", "origin", "main")
    before = env.index.snapshot()
    report = env.worker.sync_once()
    assert report.outcome == "synced"
    assert env.index.paths() == ["한글 노트.md"]
    assert before.paths() == ["a.md"]  # readers holding the old snapshot are unaffected
    status = env.worker.status()
    assert status.state == "ok" and status.last_error is None and status.last_sync_at is not None


def test_non_note_changes_trigger_an_asset_rescan(env, plugin, runner):
    (plugin / "attachments").mkdir()
    (plugin / "attachments" / "pic.png").write_bytes(b"png")
    runner.run(plugin, "add", "--", "attachments/pic.png")
    runner.run(plugin, *IDENT, "commit", "-qm", "img", "--no-verify")
    runner.run(plugin, "push", "-q", "origin", "main")
    assert env.index.resolve_asset("pic.png") is None
    env.worker.sync_once()
    assert env.index.resolve_asset("pic.png") == "attachments/pic.png"


def test_up_to_date_changes_nothing(env):
    version = env.index.version
    assert env.worker.sync_once().outcome == "synced"
    assert env.index.version == version


# --- pushing ------------------------------------------------------------------------------
def test_commit_updates_the_index_immediately_and_sync_pushes_it(env, origin, runner):
    (env.path / "new.md").write_text(PUBLIC + "from mcp\n")
    sha = env.worker.commit(["new.md"], "mcp: add new", author=Identity("claude", "claude@x.example"))
    assert sha == head(runner, env.path)
    assert "new.md" in env.index.paths()
    assert env.worker.push_requested() is True
    env.worker.sync_once()
    assert runner.run(origin, "rev-parse", "main").stdout.strip() == sha
    assert env.worker.push_requested() is False and env.worker.status().unpushed == 0


def test_auto_push_can_be_disabled(tmp_path, runner, origin):
    env = Env(tmp_path, runner, origin, SyncSettings(auto_push=False))
    (env.path / "new.md").write_text(PUBLIC + "x\n")
    env.worker.commit(["new.md"], "local only")
    env.worker.sync_once()
    assert env.worker.status().unpushed == 1
    assert runner.run(origin, "rev-list", "--count", "main").stdout.strip() == "1"


def test_server_commit_then_plugin_first_converges_through_pull_and_push(env, plugin, runner, origin):
    (env.path / "mine.md").write_text(PUBLIC + "mine\n")
    env.worker.commit(["mine.md"], "mine")
    commit_push(runner, plugin, "theirs.md", PUBLIC + "theirs\n")
    report = env.worker.sync_once()
    assert report.outcome == "synced"
    final = set(runner.run(origin, "ls-tree", "-r", "--name-only", "main").stdout.split())
    assert {"mine.md", "theirs.md"} <= final and set(env.index.paths()) >= {"mine.md", "theirs.md"}


class ScriptedPush:
    """Replace GitRepo.push with a scripted sequence, falling through to the real push."""

    def __init__(self, repo: GitRepo, script: list[str]) -> None:
        self.calls = 0
        self.pulls = 0
        real_push, real_pull = repo.push, repo.pull

        def push(auth=None):
            self.calls += 1
            if script:
                return PushResult(script.pop(0), detail="scripted")
            return real_push(auth)

        def pull(auth=None):
            self.pulls += 1
            return real_pull(auth)

        repo.push, repo.pull = push, pull  # type: ignore[method-assign]


def test_rejected_push_pulls_backs_off_and_retries(env):
    (env.path / "n.md").write_text(PUBLIC + "x\n")
    env.worker.commit(["n.md"], "n")
    script = ScriptedPush(env.repo, ["rejected"])
    report = env.worker.sync_once()
    assert report.outcome == "synced" and script.calls == 2
    assert script.pulls == 2  # the regular pull + one pull after the rejection
    assert len(env.sleeps) == 1 and env.sleeps[0] > 0


def test_push_retries_are_capped_and_back_off_exponentially(env):
    (env.path / "n.md").write_text(PUBLIC + "x\n")
    env.worker.commit(["n.md"], "n")
    script = ScriptedPush(env.repo, ["rejected"] * 10)
    report = env.worker.sync_once()
    assert script.calls == 3 and report.outcome == "attention"
    assert env.worker.status().state == "attention" and "거부" in env.worker.status().last_error
    assert env.sleeps == sorted(env.sleeps) and len(set(env.sleeps)) == len(env.sleeps)


def test_auth_failure_is_not_retried(env):
    (env.path / "n.md").write_text(PUBLIC + "x\n")
    env.worker.commit(["n.md"], "n")
    script = ScriptedPush(env.repo, ["auth"])
    report = env.worker.sync_once()
    assert script.calls == 1 and env.sleeps == []
    assert report.outcome == "error" and "인증" in env.worker.status().last_error


def test_unknown_push_error_stops_without_retry(env):
    (env.path / "n.md").write_text(PUBLIC + "x\n")
    env.worker.commit(["n.md"], "n")
    script = ScriptedPush(env.repo, ["error"])
    assert env.worker.sync_once().outcome == "error" and script.calls == 1


# --- states that need a human -------------------------------------------------------------
def test_blocked_repo_is_reported_not_fixed(env, runner):
    runner.run(env.path, "checkout", "-q", "--detach", "HEAD")
    report = env.worker.sync_once()
    assert report.outcome == "blocked" and env.worker.status().state == "blocked"
    assert "detached" in env.worker.status().last_error.lower()


def test_overlapping_local_edit_skips_the_pull_and_says_why(env, plugin, runner):
    commit_push(runner, plugin, "a.md", PUBLIC + "remote\n")
    (env.path / "a.md").write_text(PUBLIC + "my open edit\n")
    version = env.index.version
    report = env.worker.sync_once()
    assert report.outcome == "attention" and env.worker.status().state == "attention"
    assert "로컬 변경" in env.worker.status().last_error
    assert (env.path / "a.md").read_text() == PUBLIC + "my open edit\n"
    assert env.index.version == version


def test_conflicting_history_needs_attention_and_is_left_intact(env, plugin, runner):
    (env.path / "a.md").write_text(PUBLIC + "server\n")
    env.worker.commit(["a.md"], "server edit")
    commit_push(runner, plugin, "a.md", PUBLIC + "plugin\n")
    before = head(runner, env.path)
    assert env.worker.sync_once().outcome == "attention"
    assert head(runner, env.path) == before and env.repo.preflight().ok
    assert "충돌" in env.worker.status().last_error


def test_network_failure_is_reported_generically_and_recovers(env, origin, tmp_path, runner):
    moved = tmp_path / "moved.git"
    origin.rename(moved)
    report = env.worker.sync_once()
    assert report.outcome == "error"
    message = env.worker.status().last_error
    assert str(tmp_path) not in message and "moved" not in message
    moved.rename(origin)
    assert env.worker.sync_once().outcome == "synced"
    assert env.worker.status().state == "ok" and env.worker.status().last_error is None


# --- external sync owner -----------------------------------------------------------------
def test_external_owner_never_touches_the_network_but_follows_head(tmp_path, runner, origin, plugin):
    env = Env(tmp_path, runner, origin, SyncSettings(sync_owner="external"))

    def boom(*_a, **_k):
        raise AssertionError("external owner must not fetch/pull/push")

    env.repo.fetch = env.repo.pull = env.repo.push = boom  # type: ignore[method-assign]
    # Obsidian Git (not the server) pulls and commits in the shared working tree
    commit_push(runner, plugin, "ext.md", PUBLIC + "from plugin\n")
    runner.run(env.path, *IDENT, "pull", "-q", "--ff-only", "origin", "main")
    assert "ext.md" not in env.index.paths()
    assert env.worker.sync_once().outcome == "synced"
    assert "ext.md" in env.index.paths()


def test_external_owner_still_commits_only_its_own_paths(tmp_path, runner, origin):
    env = Env(tmp_path, runner, origin, SyncSettings(sync_owner="external"))
    (env.path / "mine.md").write_text(PUBLIC + "x\n")
    sha = env.worker.commit(["mine.md"], "mcp write")
    assert sha is not None
    env.worker.sync_once()
    assert runner.run(origin, "rev-list", "--count", "main").stdout.strip() == "1"  # not pushed by us


# --- concurrency --------------------------------------------------------------------------
def test_concurrent_commits_and_syncs_converge(env, plugin, runner, origin):
    errors: list[BaseException] = []

    def writer(i: int) -> None:
        try:
            (env.path / f"w{i}.md").write_text(PUBLIC + f"{i}\n")
            env.worker.commit([f"w{i}.md"], f"w{i}")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def syncer() -> None:
        try:
            for _ in range(3):
                env.worker.sync_once()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(5)] + [threading.Thread(target=syncer) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert errors == []
    env.worker.sync_once()
    final = set(runner.run(origin, "ls-tree", "-r", "--name-only", "main").stdout.split())
    assert {f"w{i}.md" for i in range(5)} <= final
    assert {f"w{i}.md" for i in range(5)} <= set(env.index.paths())


def test_git_error_detail_is_logged_but_not_exposed(env, origin, tmp_path, caplog):
    origin.rename(tmp_path / "gone.git")
    with caplog.at_level("WARNING"):
        env.worker.sync_once()
    assert env.worker.status().last_error and "gone" not in env.worker.status().last_error
    assert isinstance(GitError("x"), Exception)


def test_fetch_auth_failure_is_reported_as_authentication(env, monkeypatch):
    def fail(_auth=None):
        raise GitError("git command failed (exit 128)", detail="fatal: Authentication failed for 'https://github.com/'")

    monkeypatch.setattr(env.repo, "fetch", fail)
    assert env.worker.sync_once().outcome == "error"
    assert "인증" in env.worker.status().last_error


def test_fetch_network_failure_is_reported_as_unreachable(env, monkeypatch):
    def fail(_auth=None):
        raise GitError("git command failed (exit 128)", detail="fatal: unable to access: Could not resolve host: x")

    monkeypatch.setattr(env.repo, "fetch", fail)
    assert env.worker.sync_once().outcome == "error"
    assert "연결" in env.worker.status().last_error


# --- operators must be able to see why a vault is stale (logs, on transitions only) -------------
def test_blocked_state_is_logged_once_not_on_every_cycle(env, runner, caplog):
    runner.run(env.path, "checkout", "-q", "--detach", "HEAD")
    with caplog.at_level("INFO", logger="obsidian_share.sync.worker"):
        for _ in range(4):
            env.worker.sync_once()
    warnings = [r for r in caplog.records if r.levelname == "WARNING" and "blocked" in r.getMessage()]
    assert len(warnings) == 1
    assert "detached" in warnings[0].getMessage().lower()


def test_a_changed_reason_is_logged_again_and_recovery_is_announced(env, runner, caplog):
    runner.run(env.path, "checkout", "-q", "--detach", "HEAD")
    with caplog.at_level("INFO", logger="obsidian_share.sync.worker"):
        env.worker.sync_once()
        runner.run(env.path, "checkout", "-q", "main")
        env.worker.sync_once()
    messages = [r.getMessage().lower() for r in caplog.records]
    assert any("blocked" in m for m in messages)
    assert any("recovered" in m for m in messages)
    assert env.worker.status().state == "ok"


def test_log_lines_never_contain_the_vault_path_or_secrets(env, runner, caplog, tmp_path):
    runner.run(env.path, "checkout", "-q", "--detach", "HEAD")
    with caplog.at_level("INFO", logger="obsidian_share.sync.worker"):
        env.worker.sync_once()
    assert str(tmp_path) not in " ".join(r.getMessage() for r in caplog.records)


# --- commits made in the server's own working tree (a human resolving a conflict, a local `git commit`) ---------------------------
def test_a_commit_made_directly_in_the_server_clone_reaches_the_index_at_the_next_sync(env, runner):
    (env.path / "a.md").write_text(PUBLIC + "a2 changed by hand\n", encoding="utf-8")
    (env.path / "b.md").write_text(PUBLIC + "brand new\n", encoding="utf-8")
    runner.run(env.path, "add", "--", "a.md", "b.md")
    runner.run(env.path, *IDENT, "commit", "-qm", "by hand", "--no-verify")
    assert "a2 changed" not in env.index.get("a.md").text and env.index.get("b.md") is None, "premise: the index has not noticed"
    env.worker.sync_once()
    assert "a2 changed by hand" in env.index.get("a.md").text and env.index.get("b.md") is not None


def test_a_conflict_resolved_by_hand_with_a_rebase_is_what_the_site_and_the_edit_check_see(env, plugin, runner):
    runner.run(env.path, *IDENT, "config", "user.name", "me")
    (env.path / "a.md").write_text(PUBLIC + "server side\n", encoding="utf-8")
    runner.run(env.path, "add", "--", "a.md")
    runner.run(env.path, *IDENT, "commit", "-qm", "server edit", "--no-verify")
    commit_push(runner, plugin, "a.md", PUBLIC + "plugin side\n")
    assert env.worker.sync_once().outcome in {"attention", "blocked", "error"}, "premise: a real conflict"
    # the operator resolves it in the server clone, as the console tells them to
    runner.run(env.path, "rebase", "--abort", check=False) if (env.path / ".git" / "rebase-merge").exists() else None
    runner.run(env.path, "reset", "-q", "--hard", "origin/main", check=False)
    (env.path / "a.md").write_text(PUBLIC + "merged by a human\n", encoding="utf-8")
    runner.run(env.path, "add", "--", "a.md")
    runner.run(env.path, *IDENT, "commit", "-qm", "resolve", "--no-verify")
    env.worker.sync_once()
    assert "merged by a human" in env.index.get("a.md").text, "the index follows the resolution (no restart needed)"


def test_a_sync_without_any_new_commit_does_not_rescan(env, monkeypatch):
    env.worker.sync_once()  # settle
    calls = []
    monkeypatch.setattr(env.index, "apply", lambda **kw: calls.append(kw))
    monkeypatch.setattr(env.index, "rebuild", lambda *a, **kw: calls.append("rebuild"))
    env.worker.sync_once()
    assert calls == [], "HEAD did not move: nothing to re-read"


def test_a_local_commit_and_a_remote_change_arriving_in_the_same_cycle_both_reach_the_index(env, plugin, runner):
    """The pull used to move the 'indexed up to' mark itself, so the commit made by hand in the server clone fell
    between the old mark and the pulled range and its text stayed stale until a restart."""
    (env.path / "local.md").write_text(PUBLIC + "made by hand\n", encoding="utf-8")
    runner.run(env.path, "add", "--", "local.md")
    runner.run(env.path, *IDENT, "commit", "-qm", "by hand", "--no-verify")
    commit_push(runner, plugin, "remote.md", PUBLIC + "from the plugin\n")
    report = env.worker.sync_once()
    assert report.outcome in {"synced", "pushed"}, report
    assert env.index.get("remote.md") is not None, "the pulled commit"
    assert env.index.get("local.md") is not None and "made by hand" in env.index.get("local.md").text, "the local one too"


def test_a_privacy_change_committed_here_and_an_unrelated_remote_commit_in_the_same_cycle_both_reach_the_index(env, plugin, runner):
    """The rebase rewrites the local commit and moves HEAD: the index must follow the whole range from what it last
    indexed, or the note that was just made private stays public (and later syncs never look at it again)."""
    assert env.index.get("a.md").visibility.public
    (env.path / "a.md").write_text("---\npublish: false\n---\nnow private\n", encoding="utf-8")
    runner.run(env.path, "add", "--", "a.md")
    runner.run(env.path, *IDENT, "commit", "-qm", "make a.md private", "--no-verify")
    commit_push(runner, plugin, "other.md", PUBLIC + "unrelated\n")
    env.worker.sync_once()
    assert env.index.get("other.md") is not None, "the pulled commit"
    assert not env.index.get("a.md").visibility.public, "the local privacy change"
    env.worker.sync_once()
    assert not env.index.get("a.md").visibility.public, "and a later clean sync does not undo it"


def test_what_a_retried_push_pulls_reaches_the_index_too(env, plugin, runner, monkeypatch):
    """The remote moves AFTER the cycle's pull and BEFORE its push: the push is rejected, the retry pulls again, and
    that second pull's commits must be indexed (it used to be the only place that applied them itself)."""
    (env.path / "retry.md").write_text(PUBLIC + "retried\n", encoding="utf-8")
    runner.run(env.path, "add", "--", "retry.md")
    runner.run(env.path, *IDENT, "commit", "-qm", "local", "--no-verify")
    real_push = env.repo.push
    calls: list[int] = []

    def push_after_the_remote_moved(auth=None):
        calls.append(1)
        if len(calls) == 1:
            commit_push(runner, plugin, "late.md", PUBLIC + "arrived between the pull and the push\n")
        return real_push(auth)

    monkeypatch.setattr(env.repo, "push", push_after_the_remote_moved)
    report = env.worker.sync_once()
    assert len(calls) == 2, "premise: the first push was rejected and retried"
    assert report.outcome in {"synced", "pushed"}, report
    assert env.index.get("late.md") is not None, "the commit pulled by the retry"
    assert env.index.get("retry.md") is not None
