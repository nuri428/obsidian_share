"""Safe git execution.

Everything that touches git goes through ``GitRunner``. It assumes the repository (which the
server may have *adopted* rather than created) and the admin-supplied remote URL are hostile:

* the environment is rebuilt from an allowlist (no inherited ``GIT_DIR``, ``GIT_SSH_COMMAND``…)
* dangerous repo-config keys (hooks, fsmonitor, sshCommand, credential helpers…) are overridden
  on the command line, which outranks the repository's own ``.git/config``
* only https/ssh transports are allowed, prompts are disabled, subprocess never uses a shell
* credentials reach git through an askpass helper that only answers for ONE pinned host
* stderr is redacted before it is stored or shown; callers get a generic ``public_message``
"""

from __future__ import annotations

import ipaddress
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from obsidian_share.sync.credentials import Credential

DEFAULT_TIMEOUT = 120.0
_URL_CHARS = re.compile(r"[A-Za-z0-9._~:/@%+\-\[\]]+")
_HOSTNAME = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*")
_SCP = re.compile(
    r"(?P<user>[A-Za-z0-9_][A-Za-z0-9_.-]{0,31})@(?P<host>[A-Za-z0-9][A-Za-z0-9.-]*)"
    r":(?P<path>[A-Za-z0-9_.~][A-Za-z0-9_./~%+-]*)"
)
_SSH_USER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,31}")
_NUMERIC_HOST = re.compile(r"[0-9.xX]+")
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
_USERINFO = re.compile(r"((?:https?|ssh)://)[^/@\s'\"]+@")


def redact(text: str, *, secrets: Iterable[str] = ()) -> str:
    """Strip URL userinfo and any known secret values from text destined for logs or UI."""
    cleaned = _USERINFO.sub(r"\1***@", text)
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
    if scheme == "https" and ("@" in parts.netloc):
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
        if _NUMERIC_HOST.fullmatch(host):
            raise ValueError("ambiguous numeric host") from None  # decimal/hex IPv4 tricks
        if not _HOSTNAME.fullmatch(host):
            raise ValueError("invalid host name") from None
        if not allow_private and (host in _BLOCKED_HOSTS or host.endswith(_BLOCKED_SUFFIXES)):
            raise ValueError("host is not allowed") from None
        return
    blocked = (
        address.is_private or address.is_loopback or address.is_link_local
        or address.is_reserved or address.is_multicast or address.is_unspecified
    )
    if blocked and not allow_private:
        raise ValueError("private, loopback and link-local addresses are not allowed")


def validate_remote_url(url: str, *, allow_private_hosts: bool = False) -> str:
    """Validate an admin-supplied remote; returns it unchanged or raises ValueError.

    Static checks cannot see what a DNS name resolves to, so deployments must also block
    private/metadata ranges at the network egress.
    """
    _scheme, host = _parse_remote(url)
    _check_host(host, allow_private=allow_private_hosts)
    return url


def host_of(url: str) -> str:
    """Lower-cased host of a (previously validated) remote, used to pin credentials."""
    return _parse_remote(url)[1]


# ---- askpass pinned to one host ---------------------------------------------------------------
_ASKPASS_HELPER = '''\
import os, re, sys
prompt = sys.argv[1] if len(sys.argv) > 1 else ""
pin = os.environ.get("OBS_SHARE_PIN_HOST", "").strip().lower()
found = re.search(r"'https?://(?:[^@/']*@)?([^/:']+)(?::\\d+)?[^']*'", prompt, re.I)
host = found.group(1).lower() if found else ""
if not pin or host != pin:
    sys.exit(1)
if prompt.lower().startswith("username"):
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


def ensure_askpass(directory: Path) -> Path:
    """Create (idempotently) the private askpass wrapper and return its path."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    helper = directory / "askpass_helper.py"
    wrapper = directory / "askpass.sh"
    script = f"#!/bin/sh\nexec {shlex.quote(os.fspath(Path(shutil.which('python3') or '/usr/bin/python3')))} "
    # The interpreter running the server is the one guaranteed to exist; prefer it.
    import sys

    script = f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(os.fspath(helper))} \"$@\"\n"
    for path, content in ((helper, _ASKPASS_HELPER), (wrapper, script)):
        if not path.exists() or path.read_text(encoding="utf-8") != content:
            path.write_text(content, encoding="utf-8")
        path.chmod(0o700)
    return wrapper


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
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._askpass = ensure_askpass(home / "askpass")

    def base_args(self) -> list[str]:
        settings = [
            "core.fsmonitor=",  # empty disables it on old and new git alike
            "core.hooksPath=/dev/null",
            "core.sshCommand=ssh",
            "credential.helper=",
            "core.pager=cat",
            "submodule.recurse=false",
            "http.followRedirects=false",
            "commit.gpgsign=false",
            "tag.gpgsign=false",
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
        parts = ["ssh", "-F", "/dev/null", "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                 "-o", "StrictHostKeyChecking=yes"]
        if self._known_hosts is not None:
            parts += ["-o", f"UserKnownHostsFile={self._known_hosts}"]
        if self._ssh_key is not None:
            parts += ["-i", os.fspath(self._ssh_key)]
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
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_ALLOW_PROTOCOL": self._protocols,
            "GIT_SSH_COMMAND": self._ssh_command(),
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
    ) -> GitResult:
        command = [self._git, *self.base_args()]
        if repo is not None:
            command += ["-C", os.fspath(Path(repo).resolve())]
        command += list(args)

        extra: dict[str, str] = {}
        secrets: Sequence[str] = ()
        if credential is not None:
            if not pin_host:
                raise GitError("a credential requires a pinned host")
            extra = {
                "GIT_ASKPASS": os.fspath(self._askpass),
                "OBS_SHARE_PAT": credential.token,
                "OBS_SHARE_PIN_HOST": pin_host.lower(),
            }
            secrets = (credential.token,)
        try:
            done = subprocess.run(
                command,
                capture_output=True,
                text=True,
                input=input_text,
                timeout=self._timeout if timeout is None else timeout,
                env=self.environment(extra),
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise GitError("git command timed out") from None
        except OSError as exc:
            raise GitError("git could not be started", detail=redact(str(exc))) from None

        result = GitResult(done.returncode, done.stdout, redact(done.stderr, secrets=secrets))
        if check and result.returncode != 0:
            raise GitError(
                f"git command failed (exit {result.returncode})",
                detail=result.stderr.strip(),
                returncode=result.returncode,
            )
        return result
