"""Safe git execution.

Everything that touches git goes through ``GitRunner``. It assumes the repository (which the
server may have *adopted* rather than created) and the admin-supplied remote URL are hostile:

* the environment is rebuilt from an allowlist (no inherited ``GIT_DIR``, ``GIT_SSH_COMMAND``…)
* dangerous repo-config keys (hooks, fsmonitor, sshCommand, credential helpers, askpass,
  signature checks, autostash…) are overridden on the command line, which outranks the
  repository's own ``.git/config``. Keys with attacker-chosen names (filter/merge/diff drivers,
  scoped http settings) cannot be pre-empted this way and are refused by ``sync.adopt``.
* only https/ssh transports are allowed, prompts are disabled, no shell, children are killed
  as a group on timeout
* credentials reach git through an askpass helper that only answers for ONE pinned host and
  only for a strictly parsed prompt; with no credential a deny-only helper is installed
* stderr is redacted before it is stored or shown; callers get a generic ``public_message``
"""

from __future__ import annotations

import contextlib
import ipaddress
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from obsidian_share.sync.credentials import Credential

log = logging.getLogger(__name__)
DEFAULT_TIMEOUT = 120.0
MIN_RECOMMENDED_GIT = (2, 39)
MAX_OUTPUT_CHARS = 5_000_000
_TERMINATE_GRACE = 3.0

_URL_CHARS = re.compile(r"[A-Za-z0-9._~:/@%+\-\[\]]+")
_HOSTNAME = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*")
_NUMERIC_LABEL = re.compile(r"[0-9]+|0[xX][0-9a-fA-F]*")
_SCP = re.compile(
    r"(?P<user>[A-Za-z0-9_][A-Za-z0-9_.-]{0,31})@(?P<host>[A-Za-z0-9][A-Za-z0-9.-]*)"
    r":(?P<path>[A-Za-z0-9_.~][A-Za-z0-9_./~%+-]*)"
)
_SSH_USER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,31}")
_BLOCKED_HOSTS = frozenset({"localhost", "metadata.google.internal"})
_BLOCKED_SUFFIXES = (".localhost", ".internal", ".local")
_PASSTHROUGH_ENV = ("SSL_CERT_FILE", "SSL_CERT_DIR", "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy")


class GitError(Exception):
    """A git invocation failed. ``public_message`` is safe to show in the admin UI; the redacted
    ``detail`` is for server logs only (raw git output can reveal internal hosts)."""

    def __init__(self, public_message: str, *, detail: str = "", returncode: int | None = None) -> None:
        super().__init__(public_message)
        self.public_message = public_message
        self.detail = detail
        self.returncode = returncode


@dataclass(frozen=True)
class GitResult:
    returncode: int
    stdout: str
    stderr: str


# ---- redaction --------------------------------------------------------------------------
# Greedy up to the LAST '@' before the path, so a password that contains '@' is fully hidden.
_USERINFO = re.compile(r"((?:https?|ssh)://)[^/\s'\"]*@")


_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def redact(text: str, *, secrets: Iterable[str] = ()) -> str:
    """Strip URL userinfo, known secret values and control characters from text destined for
    logs or UI. A hostile remote controls `remote:` messages and file names, and escape
    sequences or CR/NUL in them could forge log lines."""
    cleaned = _CONTROL.sub(" ", _USERINFO.sub(r"\1***@", text))
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "***")
    return cleaned


# ---- remote URL validation ----------------------------------------------------------------
def _parse_remote(url: str) -> tuple[str, str]:
    """Return ``(scheme, host)`` for a syntactically safe remote or raise ValueError."""
    if not url or url.startswith("-") or not _URL_CHARS.fullmatch(url):
        raise ValueError("unsupported characters in remote URL")
    if "://" not in url:
        scp = _SCP.fullmatch(url)
        if scp is None:
            raise ValueError("remote must be an https:// or ssh:// URL or user@host:path")
        _check_path("/" + scp.group("path"))
        return "ssh", scp.group("host").lower()
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in {"https", "ssh"}:
        raise ValueError("only https and ssh remotes are allowed")
    if parts.query or parts.fragment:
        raise ValueError("query strings and fragments are not allowed")
    if scheme == "https" and "@" in parts.netloc:
        raise ValueError("credentials must not be embedded in the URL")
    if scheme == "ssh" and parts.username is not None and not _SSH_USER.fullmatch(parts.username):
        raise ValueError("invalid ssh user")
    if parts.password is not None:
        raise ValueError("credentials must not be embedded in the URL")
    host = (parts.hostname or "").lower()
    parts.port  # noqa: B018 - raises ValueError for an out-of-range port
    _check_path(parts.path)
    return scheme, host


def _check_path(path: str) -> None:
    if len(path) < 2 or not path.startswith("/"):
        raise ValueError("remote needs a repository path")
    if any(segment == ".." for segment in path.split("/")):
        raise ValueError("path traversal in remote URL")


def _check_host(host: str, *, allow_private: bool) -> None:
    if not host:
        raise ValueError("remote has no host")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        if all(_NUMERIC_LABEL.fullmatch(label) for label in labels):
            # decimal / octal / hex IPv4 spellings (2130706433, 0x7f.0.0.1, 0177.0.0.1) that
            # resolvers accept but ipaddress does not
            raise ValueError("ambiguous numeric host") from None
        if not _HOSTNAME.fullmatch(host):
            raise ValueError("invalid host name") from None
        if not allow_private:
            if len(labels) < 2:
                raise ValueError("single-label hosts (internal service names) are not allowed") from None
            if host in _BLOCKED_HOSTS or host.endswith(_BLOCKED_SUFFIXES):
                raise ValueError("host is not allowed") from None
        return
    if not allow_private and not address.is_global:
        raise ValueError("only globally routable addresses are allowed")


def validate_remote_url(url: str, *, allow_private_hosts: bool = False) -> str:
    """Validate an admin-supplied remote; returns it unchanged or raises ValueError.

    Static checks cannot see what a DNS name resolves to, so deployments must also block
    private/metadata ranges at the network egress.
    """
    scheme, host = _parse_remote(url)
    if scheme == "ssh":
        # The runner has no ssh key and no known_hosts to offer, so an ssh remote could never authenticate, and git's
        # own message would send the operator to the access token. Say so up front instead.
        raise ValueError("ssh remotes are not supported yet: use the repository's https:// address with an access token (PAT)")
    _check_host(host, allow_private=allow_private_hosts)
    return url


def host_of(url: str) -> str:
    """Lower-cased host of a (previously validated) remote, used to pin credentials."""
    return _parse_remote(url)[1]


# ---- askpass pinned to one host ---------------------------------------------------------------
_ASKPASS_HELPER = '''\
import os, re, sys
from urllib.parse import urlsplit
prompt = sys.argv[1] if len(sys.argv) > 1 else ""
pin = os.environ.get("OBS_SHARE_PIN_HOST", "").strip().lower()
# Strictly "<Kind> for '<url>': ". A quote inside the url part makes the match fail, which
# defeats prompts like  Password for 'https://pinned.host'@evil.com':  that fooled a loose regex.
found = re.fullmatch(r"(Username|Password) for '([^']*)': ?", prompt)
if not pin or not found:
    sys.exit(1)
kind, url = found.groups()
try:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
except ValueError:
    sys.exit(1)
if parts.scheme != "https" or host != pin:
    sys.exit(1)
if kind == "Username":
    print(os.environ.get("OBS_SHARE_GIT_USER") or "git")
    sys.exit(0)
token = os.environ.get("OBS_SHARE_PAT", "")
path = os.environ.get("OBS_SHARE_PAT_FILE", "")
if not token and path:
    try:
        token = open(path, encoding="utf-8").read().strip()
    except OSError:
        token = ""
if not token:
    sys.exit(1)
print(token)
'''


def _write_private(path: Path, content: str) -> None:
    """Atomically (re)write a 0700 file only when its content changed."""
    if path.exists() and path.read_text(encoding="utf-8") == content:
        path.chmod(0o700)
        return
    descriptor, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(tmp_name, 0o700)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def ensure_askpass(directory: Path) -> Path:
    """Create (idempotently) the private askpass wrapper and return its path."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    helper = directory / "askpass_helper.py"
    wrapper = directory / "askpass.sh"
    script = f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(os.fspath(helper))} "$@"\n'
    _write_private(helper, _ASKPASS_HELPER)
    _write_private(wrapper, script)
    return wrapper


def _parse_version(text: str) -> tuple[int, ...]:
    found = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text)
    return tuple(int(part) for part in found.groups() if part is not None) if found else ()


# ---- runner ---------------------------------------------------------------------------------------
class GitRunner:
    def __init__(
        self,
        *,
        home: Path,
        allowed_protocols: str = "https:ssh",
        ssh_key: Path | None = None,
        known_hosts: Path | None = None,
        default_timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        git = shutil.which("git")
        if git is None:
            raise GitError("git executable not found")
        self._git = git
        self._home = home
        self._protocols = allowed_protocols
        self._ssh_key = ssh_key
        self._known_hosts = known_hosts
        self._timeout = default_timeout
        self._running: set[subprocess.Popen[str]] = set()
        self._interruptible: set[subprocess.Popen[str]] = set()  # the running ones that talk to a remote
        self._stopped: set[subprocess.Popen[str]] = set()  # the ones abort_running() signalled
        self._running_lock = threading.Lock()
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._askpass = ensure_askpass(home / "askpass")
        self.git_version = _parse_version(self._version_text())
        if self.git_version and self.git_version < MIN_RECOMMENDED_GIT:
            log.warning(
                "git %s is older than the recommended %s: it lacks many security fixes",
                ".".join(map(str, self.git_version)),
                ".".join(map(str, MIN_RECOMMENDED_GIT)),
            )

    def _version_text(self) -> str:
        try:
            done = subprocess.run(
                [self._git, "--version"], capture_output=True, text=True, timeout=20, check=False,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            )
            return done.stdout
        except (OSError, subprocess.TimeoutExpired):
            return ""

    def base_args(self) -> list[str]:
        settings = [
            "core.fsmonitor=",  # empty disables it on old and new git alike
            "core.hooksPath=/dev/null",
            "core.sshCommand=ssh",
            "core.askpass=",
            "credential.helper=",
            "core.pager=cat",
            "core.protectNTFS=true",
            "core.protectHFS=true",
            "submodule.recurse=false",
            "http.followRedirects=false",
            "commit.gpgsign=false",
            "tag.gpgsign=false",
            "merge.verifySignatures=false",
            "log.showSignature=false",
            "gpg.program=/bin/false",
            "merge.autoStash=false",
            "rebase.autoStash=false",
            "transfer.fsckObjects=true",
            "gc.auto=0",
            "color.ui=false",
            "protocol.ext.allow=never",
        ]
        if "file" not in self._protocols.split(":"):
            settings.append("protocol.file.allow=never")
        args: list[str] = []
        for setting in settings:
            args += ["-c", setting]
        return args

    def _ssh_command(self) -> str:
        known_hosts = os.fspath(self._known_hosts) if self._known_hosts else "/dev/null"
        parts = [
            "ssh", "-F", "/dev/null",
            "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "IdentityAgent=none", "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", f"UserKnownHostsFile={known_hosts}",
        ]
        # ssh resolves its home via getpwuid, not $HOME, so without an explicit key it would
        # happily use the real ~/.ssh identities.
        parts += ["-i", os.fspath(self._ssh_key)] if self._ssh_key else ["-o", "IdentityFile=/dev/null"]
        return shlex.join(parts)

    def environment(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        """Allowlisted environment: nothing is inherited except PATH and a few TLS/proxy knobs."""
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.fspath(self._home),
            "XDG_CONFIG_HOME": os.fspath(self._home),
            "LC_ALL": "C",
            "LANG": "C",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",  # `git status` must not take index.lock from under Obsidian
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_ALLOW_PROTOCOL": self._protocols,
            "GIT_SSH_COMMAND": self._ssh_command(),
            # Always installed: without a credential the helper has no pinned host and denies
            # everything, so a repo-level core.askpass can never be reached.
            "GIT_ASKPASS": os.fspath(self._askpass),
        }
        for name in _PASSTHROUGH_ENV:
            if name in os.environ:
                env[name] = os.environ[name]
        env.update(extra or {})
        return env

    def run(
        self,
        repo: Path | None,
        *args: str,
        credential: Credential | None = None,
        pin_host: str | None = None,
        timeout: float | None = None,
        check: bool = True,
        input_text: str | None = None,
        raw: bool = False,
        git_dir: Path | None = None,
        interruptible: bool | None = None,
    ) -> GitResult:
        """Run git. ``raw=True`` skips the neutralising ``-c`` flags (only for read-only config
        inspection, which executes nothing). ``git_dir`` pins ``--git-dir/--work-tree`` so git
        can never "discover" a different repository by walking up from ``repo``."""
        command = [self._git, *([] if raw else self.base_args())]
        if repo is not None:
            resolved = os.fspath(Path(repo).resolve())
            command += ["-C", resolved]
            if git_dir is not None:
                command += [f"--git-dir={os.fspath(git_dir)}", f"--work-tree={resolved}"]
        command += list(args)

        extra: dict[str, str] = {}
        secrets: Sequence[str] = ()
        if credential is not None:
            if not pin_host:
                raise GitError("a credential requires a pinned host")
            extra = {
                "OBS_SHARE_PAT": credential.token,
                "OBS_SHARE_PIN_HOST": pin_host.lower(),
            }
            secrets = (credential.token,)
        if interruptible is None:
            interruptible = _talks_to_a_remote(args)
        stdout, stderr, code = self._execute(command, extra, input_text, timeout, interruptible)
        truncated = len(stdout) > MAX_OUTPUT_CHARS or len(stderr) > MAX_OUTPUT_CHARS
        result = GitResult(code, stdout[:MAX_OUTPUT_CHARS], redact(stderr[:MAX_OUTPUT_CHARS], secrets=secrets))
        if check and truncated:
            # A silently truncated `diff --name-status` would hide deletions from the index, so
            # callers must see an error and fall back to a full rescan.
            raise GitError("git output exceeded the size limit", returncode=code)
        if check and result.returncode != 0:
            raise GitError(
                f"git command failed (exit {result.returncode})",
                detail=result.stderr.strip(),
                returncode=result.returncode,
            )
        return result

    def _execute(
        self, command: list[str], extra: Mapping[str, str], input_text: str | None, timeout: float | None, interruptible: bool = False
    ) -> tuple[str, str, int]:
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="surrogateescape",
                env=self.environment(extra),
                start_new_session=True,  # own process group: lets us kill git AND its helpers
            )
        except OSError as exc:
            raise GitError("git could not be started", detail=redact(str(exc))) from None
        with self._running_lock:
            self._running.add(process)
            if interruptible:
                self._interruptible.add(process)
        try:
            stdout, stderr = process.communicate(
                input=input_text, timeout=self._timeout if timeout is None else timeout
            )
        except subprocess.TimeoutExpired:
            _terminate_group(process)
            raise GitError("git command timed out") from None
        finally:
            with self._running_lock:
                self._running.discard(process)
                self._interruptible.discard(process)
                was_stopped = process in self._stopped
                self._stopped.discard(process)
        if was_stopped and process.returncode != 0:
            raise GitError("git command was stopped because the server is shutting down")
        return stdout, stderr, process.returncode

    def abort_running(self) -> int:
        """Stop the git commands in flight that talk to a remote (SIGTERM to the process group): a shutdown must not
        wait out a network timeout. Returns how many were signalled. Commands that change the working tree (a rebase,
        a merge, a commit) are NEVER interrupted: they finish within moments and a half-done one would leave the
        repository in a state the next start has to untangle."""
        with self._running_lock:
            processes = list(self._interruptible)
            self._stopped.update(processes)  # only these: the runner stays usable (a vault can be switched off and on)
        for process in processes:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                # the child has not made its own process group yet (it was started a moment ago): signal it directly
                with contextlib.suppress(ProcessLookupError):
                    process.terminate()
        return len(processes)


_NETWORK_COMMANDS = frozenset({"fetch", "push", "clone", "ls-remote", "pull"})


def _talks_to_a_remote(args: Sequence[str]) -> bool:
    """Is the git subcommand in ``args`` one that waits for a remote? (options and ``-c key=value`` come first)"""
    skip = False
    for token in args:
        if skip:
            skip = False
        elif token in {"-c", "-C"}:
            skip = True
        elif not token.startswith("-"):
            return token in _NETWORK_COMMANDS
    return False


def _terminate_group(process: subprocess.Popen[str]) -> None:
    """SIGTERM the whole group, escalate to SIGKILL, and reap. git-remote-https and ssh are
    children of git, so killing only git would orphan them."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            break
        try:
            process.communicate(timeout=_TERMINATE_GRACE)
            return
        except subprocess.TimeoutExpired:
            continue
    try:
        process.communicate(timeout=_TERMINATE_GRACE)
    except subprocess.TimeoutExpired:  # pragma: no cover - unkillable process
        log.error("git process %s could not be reaped", process.pid)
