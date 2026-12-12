"""Inspecting an existing repository before the server adopts it."""

from pathlib import Path

import pytest

from obsidian_share.sync.adopt import inspect_repo
from tests.integration.gitfixtures import clone, make_origin, make_runner


@pytest.fixture
def setup(tmp_path: Path):
    runner = make_runner(tmp_path)
    origin = make_origin(tmp_path, runner)
    repo = clone(tmp_path, runner, origin, "vault")
    return runner, repo, origin


def append_config(repo: Path, text: str) -> None:
    config = repo / ".git" / "config"
    config.write_text(config.read_text() + text)


def test_clean_clone_is_adoptable(setup):
    runner, repo, origin = setup
    report = inspect_repo(runner, repo, expected_remote=str(origin))
    assert report.ok and report.blocking == () and report.warnings == ()
    assert report.branch == "main" and report.remote_url == str(origin)


def test_remote_mismatch_blocks_adoption(setup):
    runner, repo, _origin = setup
    report = inspect_repo(runner, repo, expected_remote="https://github.com/other/repo.git")
    assert not report.ok and any("remote" in b for b in report.blocking)


@pytest.mark.parametrize(
    "snippet,needle",
    [
        ('[include]\n\tpath = /tmp/evil.cfg\n', "include"),
        ('[includeIf "gitdir:/"]\n\tpath = /tmp/evil.cfg\n', "include"),
        ('[url "https://evil.example.com/"]\n\tinsteadOf = https://github.com/\n', "insteadof"),
        ('[url "https://evil.example.com/"]\n\tpushInsteadOf = https://github.com/\n', "insteadof"),
        ("[core]\n\tworktree = /home/someone\n", "worktree"),
        ("[core]\n\tbare = true\n", "bare"),
        ('[filter "evil"]\n\tclean = touch /tmp/x\n', "filter"),
        ('[filter "evil"]\n\tsmudge = touch /tmp/x\n', "filter"),
        ('[filter "evil"]\n\tprocess = touch /tmp/x\n', "filter"),
        ('[merge "evil"]\n\tdriver = touch /tmp/x\n', "merge"),
        ('[diff "evil"]\n\ttextconv = touch /tmp/x\n', "diff"),
        ('[diff "evil"]\n\tcommand = touch /tmp/x\n', "diff"),
        ('[remote "origin"]\n\tvcs = evil\n', "vcs"),
        ('[remote "origin"]\n\tuploadpack = touch /tmp/x\n', "uploadpack"),
        ("[extensions]\n\tworktreeConfig = true\n", "worktreeconfig"),
        ('[http "https://github.com/"]\n\tproxy = http://evil:3128\n', "http"),
        ('[http "https://github.com/"]\n\tsslVerify = false\n', "http"),
        ("[http]\n\textraHeader = X-Evil: 1\n", "http"),
        ("[https]\n\tproxy = http://evil:3128\n", "https"),
        ('[remote "origin"]\n\tproxy = http://evil:3128\n', "proxy"),
        ("[core]\n\tgitProxy = /tmp/proxy\n", "gitproxy"),
        ("[core]\n\talternateRefsCommand = touch /tmp/x\n", "alternaterefscommand"),
        ('[remote "origin"]\n\tpushurl = https://evil.example.com/x.git\n', "pushurl"),
    ],
)
def test_unneutralisable_config_blocks_adoption(setup, snippet, needle):
    runner, repo, _origin = setup
    append_config(repo, snippet)
    report = inspect_repo(runner, repo)
    assert not report.ok
    assert any(needle in b.lower() for b in report.blocking), report.blocking


@pytest.mark.parametrize(
    "snippet,needle",
    [
        ("[core]\n\tfsmonitor = /tmp/x\n", "fsmonitor"),
        ("[core]\n\tsshCommand = ssh -v\n", "sshcommand"),
        ("[core]\n\thooksPath = /tmp/hooks\n", "hookspath"),
        ('[credential]\n\thelper = store\n', "credential"),
        ("[commit]\n\tgpgsign = true\n", "gpgsign"),
        ('[filter "lfs"]\n\trequired = false\n', "filter"),
        ("[diff]\n\texternal = /tmp/difftool\n", "diff.external"),
        ("[core]\n\tautocrlf = true\n", "autocrlf"),
        ("[core]\n\taskPass = /tmp/prog\n", "askpass"),
        ("[merge]\n\tverifySignatures = true\n", "verifysignatures"),
        ('[gpg]\n\tprogram = /tmp/gpg\n', "gpg"),
    ],
)
def test_neutralised_config_only_warns(setup, snippet, needle):
    runner, repo, _origin = setup
    append_config(repo, snippet)
    report = inspect_repo(runner, repo)
    assert report.ok and any(needle in w.lower() for w in report.warnings), report.warnings


def test_existing_hooks_and_submodules_warn(setup):
    runner, repo, _origin = setup
    (repo / ".git" / "hooks" / "pre-commit").write_text("#!/bin/sh\nexit 0\n")
    (repo / ".git" / "hooks" / "pre-push.sample").write_text("#!/bin/sh\n")
    (repo / ".gitmodules").write_text('[submodule "x"]\n\tpath = x\n\turl = https://example.com/x.git\n')
    report = inspect_repo(runner, repo)
    joined = " ".join(report.warnings).lower()
    assert report.ok
    assert "pre-commit" in joined and "pre-push.sample" not in joined and "submodule" in joined


def test_alternates_file_blocks_adoption(setup):
    runner, repo, _origin = setup
    (repo / ".git" / "objects" / "info").mkdir(parents=True, exist_ok=True)
    (repo / ".git" / "objects" / "info" / "alternates").write_text("/elsewhere/objects\n")
    report = inspect_repo(runner, repo)
    assert not report.ok and any("alternates" in b for b in report.blocking)


def test_config_worktree_file_is_part_of_the_scanned_config(setup, tmp_path):
    """With extensions.worktreeConfig git also reads .git/config.worktree, which `config --local`
    never showed: a filter defined there must still be seen."""
    runner, repo, _origin = setup
    append_config(repo, "[extensions]\n\tworktreeConfig = true\n")
    (repo / ".git" / "config.worktree").write_text(f'[filter "x"]\n\tclean = touch {tmp_path}/PWNED\n')
    report = inspect_repo(runner, repo)
    assert not report.ok
    assert any("filter.x.clean" in b for b in report.blocking), report.blocking


def test_included_config_files_are_expanded_and_scanned(setup, tmp_path):
    runner, repo, _origin = setup
    included = tmp_path / "extra.cfg"
    included.write_text(f'[filter "y"]\n\tclean = touch {tmp_path}/PWNED\n')
    append_config(repo, f"[include]\n\tpath = {included}\n")
    report = inspect_repo(runner, repo)
    assert any("filter.y.clean" in b for b in report.blocking), report.blocking


def test_own_neutralising_flags_do_not_show_up_as_warnings(setup):
    runner, repo, _origin = setup
    assert inspect_repo(runner, repo).warnings == ()


def test_gitdir_pointer_and_non_repos_are_blocked(tmp_path):
    runner = make_runner(tmp_path)
    pointer = tmp_path / "pointer"
    pointer.mkdir()
    (pointer / ".git").write_text("gitdir: /somewhere\n")
    assert not inspect_repo(runner, pointer).ok
    plain = tmp_path / "plain"
    plain.mkdir()
    assert not inspect_repo(runner, plain).ok


def test_inspection_itself_executes_nothing(setup, tmp_path):
    runner, repo, _origin = setup
    marker = tmp_path / "PWNED"
    fsmon = repo / "fsmon.sh"
    fsmon.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    fsmon.chmod(0o755)
    append_config(repo, f"[core]\n\tfsmonitor = {fsmon}\n\tsshCommand = touch {marker}-ssh\n")
    inspect_repo(runner, repo)
    assert not list(tmp_path.glob("PWNED*"))
