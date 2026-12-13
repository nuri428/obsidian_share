"""Safe git execution: URL validation, neutralised repo config, redaction, askpass pinning."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from obsidian_share.core.slug import SlugError, validate_slug
from obsidian_share.sync.credentials import resolve_credential
from obsidian_share.sync.gitcmd import (
    GitError,
    GitRunner,
    ensure_askpass,
    host_of,
    redact,
    validate_remote_url,
)

# --- remote URL validation ---------------------------------------------------------------
VALID = [
    "https://github.com/nuri428/obsidian_share.git",
    "https://git.example.com:8443/team/vault.git",
]
INVALID = [
    "",
    "   ",
    "-oProxyCommand=evil",
    "--upload-pack=touch /tmp/x",
    "file:///etc/passwd",
    "/local/path/repo",
    "../repo",
    "ext::sh -c id",
    "http://insecure.example.com/x.git",
    "ftp://example.com/x.git",
    "git://example.com/x.git",
    "https://user:pass@github.com/x.git",
    "https://token@github.com/x.git",
    "https://-evil.example.com/x.git",
    "ssh://-oProxyCommand=x@host/x.git",
    "ssh://git@-host/x.git",
    "git@-bad:x.git",
    "git@host:-x.git",
    "https://example.com/x y.git",
    "https://example.com/x\n.git",
    "https://example.com/../x.git",
    "https://example.com",
    "https://localhost/x.git",
    "https://sub.localhost/x.git",
    "https://127.0.0.1/x.git",
    "https://[::1]/x.git",
    "https://10.0.0.5/x.git",
    "https://192.168.1.2/x.git",
    "https://169.254.169.254/latest/meta-data",
    "https://metadata.google.internal/x.git",
    "https://example.com:99999/x.git",
    "https://exa mple.com/x.git",
    "https://example.com/x.git;touch x",
    "https://example.com/$(id).git",
    # numeric host spellings that resolvers treat as IPv4 (review: hex forms slipped through)
    "https://0x7f.0.0.1/x.git",
    "https://0x7f000001/x.git",
    "https://0xa9fea9fe/x.git",
    "https://2130706433/x.git",
    "https://0177.0.0.1/x.git",
    "https://100.100.100.200/x.git",  # CGNAT / Alibaba metadata, not "private" but not global
    "https://100.64.0.1/x.git",
    "https://db/x.git",  # single-label host = compose/k8s service name
    "https://redis/x.git",
    "https://example.com./x.git",
]


@pytest.mark.parametrize("url", VALID)
def test_valid_remote_urls_are_accepted(url):
    assert validate_remote_url(url) == url


@pytest.mark.parametrize("url", INVALID)
def test_dangerous_remote_urls_are_rejected(url):
    with pytest.raises(ValueError):
        validate_remote_url(url)


def test_private_hosts_can_be_allowed_explicitly_for_self_hosted_setups():
    assert validate_remote_url("https://10.0.0.5/x.git", allow_private_hosts=True)
    assert validate_remote_url("https://gitea/x.git", allow_private_hosts=True)
    with pytest.raises(ValueError):
        validate_remote_url("https://example.com/x y", allow_private_hosts=True)


def test_host_of_normalises_for_pinning():
    assert host_of("https://GitHub.com/x.git") == "github.com"
    assert host_of("git@github.com:a/b.git") == "github.com"
    assert host_of("ssh://git@git.example.com:2222/x.git") == "git.example.com"


# --- slugs -------------------------------------------------------------------------------
@pytest.mark.parametrize("slug", ["main", "my-vault", "a1", "x" * 41])
def test_valid_slugs(slug):
    assert validate_slug(slug) == slug


@pytest.mark.parametrize(
    "slug", ["", "../x", "a/b", "A", "-a", "a_b", "x" * 42, "admin", "mcp", "hooks", "v", "static", "api", "n", "assets", "healthz", "a b", "한글"]
)
def test_invalid_or_reserved_slugs(slug):
    with pytest.raises(SlugError):
        validate_slug(slug)


# --- redaction ---------------------------------------------------------------------------
def test_redact_hides_url_userinfo_and_secrets():
    text = "fatal: unable to access 'https://user:ghp_SECRET123@github.com/x.git/': denied (ghp_SECRET123)"
    out = redact(text, secrets=("ghp_SECRET123",))
    assert "ghp_SECRET123" not in out and "user:" not in out
    assert "https://***@github.com/x.git/" in out


def test_redact_handles_at_signs_inside_the_password():
    out = redact("fatal: https://user:p@ss@host.example/x.git denied")
    assert "p@ss" not in out and "ss@" not in out and "https://***@host.example/x.git" in out


def test_redact_ignores_empty_secrets():
    assert redact("plain text", secrets=("",)) == "plain text"


# --- credentials precedence ----------------------------------------------------------------
def test_credential_precedence_secret_file_then_env_then_db(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    env = {"GIT_PAT_MAIN": "from-slug-env", "GIT_PAT": "from-global-env", "GIT_PAT_ALLOWED_HOSTS": "github.com"}

    (secrets / "git_pat_main").write_text("from-secret-file\n")
    cred = resolve_credential("main", host="github.com", env=env, secrets_dir=secrets, db_value="from-db")
    assert (cred.source, cred.token) == ("secret", "from-secret-file")

    (secrets / "git_pat_main").unlink()
    cred = resolve_credential("main", host="github.com", env=env, secrets_dir=secrets, db_value="from-db")
    assert (cred.source, cred.token) == ("env", "from-slug-env")

    only_global = {"GIT_PAT": "from-global-env", "GIT_PAT_ALLOWED_HOSTS": "github.com"}
    cred = resolve_credential("main", host="github.com", env=only_global, secrets_dir=secrets, db_value="from-db")
    assert (cred.source, cred.token) == ("env", "from-global-env")

    cred = resolve_credential("main", host="github.com", env={}, secrets_dir=secrets, db_value="from-db", db_host="GitHub.com")
    assert (cred.source, cred.token) == ("db", "from-db")
    assert resolve_credential("main", host="github.com", env={}, secrets_dir=secrets, db_value="from-db", db_host="gitlab.com") is None, "typed for another host"
    assert resolve_credential("main", host="github.com", env={}, secrets_dir=secrets, db_value="from-db") is None, "no recorded host: not used"
    assert resolve_credential("main", host="github.com", env={}, secrets_dir=secrets, db_value=None) is None


def test_global_token_is_released_only_to_allowed_hosts(tmp_path):
    base = {"GIT_PAT": "global-token"}
    for env, host in [
        (base, "github.com"),  # no allow-list configured: fail closed
        ({**base, "GIT_PAT_ALLOWED_HOSTS": "github.com"}, "evil.example.com"),
        ({**base, "GIT_PAT_ALLOWED_HOSTS": "github.com"}, None),
    ]:
        assert resolve_credential("main", host=host, env=env, secrets_dir=tmp_path, db_value=None) is None
    ok = resolve_credential(
        "main", host="GitHub.com", env={**base, "GIT_PAT_ALLOWED_HOSTS": "gitlab.com, github.com"}, secrets_dir=tmp_path, db_value=None
    )
    assert ok is not None and ok.token == "global-token"


def test_secret_files_may_be_symlinks_inside_the_secrets_dir_but_not_outside(tmp_path):
    secrets = tmp_path / "secrets"
    (secrets / "..data").mkdir(parents=True)
    (secrets / "..data" / "git_pat_main").write_text("k8s-token\n")
    (secrets / "git_pat_main").symlink_to("..data/git_pat_main")  # how Kubernetes mounts secrets
    listed = {"GIT_PAT_ALLOWED_HOSTS": "github.com"}
    assert resolve_credential("main", host="github.com", env=listed, secrets_dir=secrets, db_value=None).token == "k8s-token"

    outside = tmp_path / "outside-secret"
    outside.write_text("stolen")
    (secrets / "git_pat_other").symlink_to(outside)
    assert resolve_credential("other", host="github.com", env=listed, secrets_dir=secrets, db_value=None) is None


def test_credential_slug_is_validated_before_touching_the_filesystem(tmp_path):
    with pytest.raises(SlugError):
        resolve_credential("../../etc/passwd", env={}, secrets_dir=tmp_path, db_value=None)


def test_credential_repr_never_contains_the_token(tmp_path):
    cred = resolve_credential("main", env={"GIT_PAT_MAIN": "super-secret"}, secrets_dir=tmp_path, db_value=None)
    assert "super-secret" not in repr(cred) and "super-secret" not in str(cred)


# --- askpass pinned to a host --------------------------------------------------------------
def run_askpass(script: Path, prompt: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(script), prompt],
        check=False,
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"], **env},
        timeout=20,
    )


def test_askpass_answers_only_for_the_pinned_host(tmp_path):
    script = ensure_askpass(tmp_path)
    env = {"OBS_SHARE_PAT": "tok123", "OBS_SHARE_PIN_HOST": "github.com", "OBS_SHARE_GIT_USER": "bot"}
    ok = run_askpass(script, "Password for 'https://bot@github.com': ", **env)
    assert ok.returncode == 0 and ok.stdout.strip() == "tok123"
    user = run_askpass(script, "Username for 'https://github.com': ", **env)
    assert user.stdout.strip() == "bot"
    evil = run_askpass(script, "Password for 'https://evil.example.com': ", **env)
    assert evil.returncode != 0 and "tok123" not in evil.stdout + evil.stderr
    lookalike = run_askpass(script, "Password for 'https://github.com.evil.io': ", **env)
    assert lookalike.returncode != 0 and "tok123" not in lookalike.stdout


@pytest.mark.parametrize(
    "prompt",
    [
        "Password for 'https://github.com'@evil.example.com': ",  # unanchored regexes matched the first host
        "Password for 'https://github.com@evil.example.com': ",  # userinfo trick: real host is evil
        "Password for 'http://github.com': ",  # wrong scheme
        "Password for 'ssh://github.com': ",
        "Password for 'https://github.com:8443@evil.example.com': ",
        "Password for 'https://GITHUB.COM.evil.io': ",
        "Enter passphrase for key '/home/x/.ssh/id_rsa': ",
        "Password for 'https://github.com': extra",
        "github.com",
        "",
    ],
)
def test_askpass_denies_tricky_or_unparseable_prompts(tmp_path, prompt):
    script = ensure_askpass(tmp_path)
    env = {"OBS_SHARE_PAT": "tok123", "OBS_SHARE_PIN_HOST": "github.com"}
    result = run_askpass(script, prompt, **env)
    assert result.returncode != 0 and "tok123" not in result.stdout + result.stderr


def test_askpass_accepts_scheme_port_and_case_variants_of_the_pinned_host(tmp_path):
    script = ensure_askpass(tmp_path)
    env = {"OBS_SHARE_PAT": "tok123", "OBS_SHARE_PIN_HOST": "github.com"}
    for prompt in ("Password for 'https://github.com': ", "Password for 'https://bot@GitHub.com:443': "):
        assert run_askpass(script, prompt, **env).stdout.strip() == "tok123"


def test_askpass_reads_token_file_and_refuses_without_pin(tmp_path):
    script = ensure_askpass(tmp_path)
    token_file = tmp_path / "pat"
    token_file.write_text("filetok\n")
    got = run_askpass(
        script, "Password for 'https://github.com': ", OBS_SHARE_PAT_FILE=str(token_file), OBS_SHARE_PIN_HOST="github.com"
    )
    assert got.stdout.strip() == "filetok"
    unpinned = run_askpass(script, "Password for 'https://github.com': ", OBS_SHARE_PAT="tok")
    assert unpinned.returncode != 0 and "tok" not in unpinned.stdout


def test_askpass_wrapper_is_private_and_executable(tmp_path):
    script = ensure_askpass(tmp_path)
    mode = script.stat().st_mode & 0o777
    assert mode & 0o100 and not mode & 0o077
    assert ensure_askpass(tmp_path) == script


# --- runner: hostile repo configuration must not execute anything --------------------------
@pytest.fixture
def runner(tmp_path: Path) -> GitRunner:
    return GitRunner(home=tmp_path / "home", allowed_protocols="file:https:ssh")


def make_repo(path: Path, runner: GitRunner) -> None:
    path.mkdir(parents=True)
    runner.run(path, "init", "-q")
    runner.run(path, "config", "user.name", "t")  # harmless identity for the fixture only


def test_runner_neutralises_hostile_hooks_and_config(tmp_path, runner):
    repo = tmp_path / "repo"
    make_repo(repo, runner)
    marker = tmp_path / "PWNED"
    hooks = repo / ".git" / "hooks"
    for name in ("pre-commit", "post-commit", "commit-msg", "pre-push", "post-checkout", "post-merge"):
        hook = hooks / name
        hook.write_text(f"#!/bin/sh\ntouch '{marker}-{name}'\n")
        hook.chmod(0o755)
    fsmon = repo / "fsmon.sh"
    fsmon.write_text(f"#!/bin/sh\ntouch '{marker}-fsmonitor'\n")
    fsmon.chmod(0o755)
    config = repo / ".git" / "config"
    config.write_text(
        config.read_text()
        + f"[core]\n\tfsmonitor = {fsmon}\n\tsshCommand = touch {marker}-ssh\n\thooksPath = {hooks}\n"
        + f"[credential]\n\thelper = !touch {marker}-cred\n"
    )
    (repo / "a.md").write_text("x")
    runner.run(repo, "status")
    runner.run(repo, "add", "--", "a.md")
    runner.run(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "x", "--no-verify")
    assert sorted(p.name for p in tmp_path.glob("PWNED*")) == []


def test_runner_hides_ambient_git_environment(tmp_path, runner, monkeypatch):
    repo = tmp_path / "repo"
    make_repo(repo, runner)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("GIT_SSH_COMMAND", "touch " + str(tmp_path / "PWNED-env"))
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", "touch " + str(tmp_path / "PWNED-diff"))
    assert runner.run(repo, "rev-parse", "--git-dir").stdout.strip() == ".git"
    assert not list(tmp_path.glob("PWNED*"))


def test_runner_environment_flags(tmp_path, runner):
    env = runner.environment()
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_ALLOW_PROTOCOL"] == "file:https:ssh"
    assert env["HOME"] == str(tmp_path / "home")
    assert "BatchMode=yes" in env["GIT_SSH_COMMAND"] and "IdentitiesOnly=yes" in env["GIT_SSH_COMMAND"]
    strict = GitRunner(home=tmp_path / "h2")
    assert strict.environment()["GIT_ALLOW_PROTOCOL"] == "https:ssh"
    assert "protocol.file.allow=never" in strict.base_args()
    assert "protocol.file.allow=never" not in runner.base_args()


def test_runner_blocks_file_protocol_by_default(tmp_path):
    strict = GitRunner(home=tmp_path / "home")
    origin = tmp_path / "origin.git"
    origin.mkdir()
    strict.run(origin, "init", "-q", "--bare")
    with pytest.raises(GitError):
        strict.run(None, "ls-remote", f"file://{origin}")


def test_git_error_exposes_generic_message_and_redacted_detail(tmp_path, runner):
    with pytest.raises(GitError) as info:
        runner.run(tmp_path, "rev-parse", "--git-dir")
    err = info.value
    assert "exit" in err.public_message and str(tmp_path) not in err.public_message
    assert err.returncode != 0


def test_runner_timeout_kills_the_whole_process_group(tmp_path, runner):
    marker = tmp_path / "child-survived"
    started = time.monotonic()
    with pytest.raises(GitError) as info:
        # the alias spawns a grandchild (like git-remote-https / ssh would be)
        runner.run(None, "-c", f"alias.slow=!sh -c 'sleep 3; touch {marker}' & wait", "slow", timeout=0.4)
    assert "timed out" in info.value.public_message
    assert time.monotonic() - started < 3
    time.sleep(3.2)
    assert not marker.exists(), "the grandchild must be killed with the group"


def test_runner_decodes_non_utf8_output_without_crashing(runner):
    """A pulled commit may contain a file name that is not valid UTF-8 (APFS refuses to create one,
    so emit the raw byte from a command instead). The run must not raise UnicodeDecodeError."""
    result = runner.run(None, "-c", "alias.bad=!printf 'pre-\\377-post'", "bad")
    assert result.stdout.startswith("pre-") and result.stdout.endswith("-post")


def test_runner_sets_a_deny_askpass_even_without_a_credential(tmp_path, runner):
    env = runner.environment()
    assert env["GIT_ASKPASS"].endswith("askpass.sh")
    denied = run_askpass(Path(env["GIT_ASKPASS"]), "Password for 'https://github.com': ")
    assert denied.returncode != 0 and denied.stdout.strip() == ""
    assert env["GIT_OPTIONAL_LOCKS"] == "0"


def test_runner_overrides_signature_autostash_and_protection_settings(tmp_path, runner):
    args = " ".join(runner.base_args())
    for expected in (
        "core.askpass=", "merge.autoStash=false", "rebase.autoStash=false", "merge.verifySignatures=false",
        "log.showSignature=false", "gpg.program=/bin/false", "core.protectNTFS=true", "core.protectHFS=true",
        "transfer.fsckObjects=true",
    ):
        assert expected in args, expected


def test_ssh_command_never_falls_back_to_the_real_home(tmp_path):
    cmd = GitRunner(home=tmp_path / "h").environment()["GIT_SSH_COMMAND"]
    for expected in ("IdentityAgent=none", "GlobalKnownHostsFile=/dev/null", "UserKnownHostsFile=/dev/null", "IdentityFile=/dev/null"):
        assert expected in cmd
    keyed = GitRunner(home=tmp_path / "h2", ssh_key=tmp_path / "id", known_hosts=tmp_path / "kh").environment()["GIT_SSH_COMMAND"]
    assert f"-i {tmp_path / 'id'}" in keyed and f"UserKnownHostsFile={tmp_path / 'kh'}" in keyed


def test_runner_reports_the_git_version(runner):
    assert isinstance(runner.git_version, tuple) and runner.git_version[0] >= 2


def test_raw_runs_do_not_add_neutralising_flags(tmp_path, runner):
    repo = tmp_path / "repo"
    make_repo(repo, runner)
    listed = runner.run(repo, "config", "--list", raw=True).stdout
    assert "core.hookspath" not in listed.lower()
    assert "core.hookspath=/dev/null" in runner.run(repo, "config", "--list").stdout.lower()


def test_python_is_available_for_the_askpass_wrapper():
    assert Path(sys.executable).exists()


@pytest.mark.parametrize("url", ["ssh://git@github.com/nuri428/x.git", "ssh://git@git.example.com:2222/x.git", "git@github.com:nuri428/x.git"])
def test_ssh_remotes_are_refused_with_an_explanation_because_they_could_never_authenticate(url):
    """The runner has no key and no known_hosts to offer: accepting an ssh remote would only fail later, with a
    message about the access token."""
    with pytest.raises(ValueError, match="https://.*access token"):
        validate_remote_url(url)


# --- what a shutdown may interrupt ------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "args,network",
    [
        (("fetch", "--no-tags", "origin"), True), (("push", "origin", "HEAD:refs/heads/main"), True), (("clone", "--", "u", "d"), True),
        (("ls-remote", "--heads", "--", "u"), True), (("-c", "user.name=x", "pull"), True), (("--literal-pathspecs", "fetch", "origin"), True),
        (("rebase", "origin/main"), False), (("merge", "--ff-only", "x"), False), (("commit", "--only", "--", "a.md"), False),
        (("add", "-A", "--", "a.md"), False), (("reset", "--hard"), False), (("rev-parse", "HEAD"), False),
        (("-c", "alias.fetch=!sleep 1", "log"), False), ((), False),
    ],
)
def test_only_commands_that_wait_for_a_remote_are_interruptible(args, network):
    from obsidian_share.sync.gitcmd import _talks_to_a_remote

    assert _talks_to_a_remote(args) is network


def test_a_shutdown_leaves_a_command_that_changes_the_working_tree_alone(tmp_path):
    import threading
    import time

    from obsidian_share.sync.gitcmd import GitRunner

    runner = GitRunner(home=tmp_path / "home")
    finished: list[float] = []

    def local_work() -> None:
        started = time.monotonic()
        runner.run(None, "-c", "alias.slow=!sleep 1.5", "slow", timeout=30)  # not a network subcommand: not interruptible
        finished.append(time.monotonic() - started)

    worker = threading.Thread(target=local_work)
    worker.start()
    while not runner._running:
        time.sleep(0.01)
    time.sleep(0.2)
    assert runner.abort_running() == 0, "nothing the shutdown may stop"
    worker.join(timeout=15)
    assert finished and finished[0] >= 1.4, "it ran to its end instead of being cut off half-way"
