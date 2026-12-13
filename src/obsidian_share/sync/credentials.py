"""Git credential lookup: Docker secret file > environment > value stored in the DB.

Tokens are wrapped in a ``Credential`` whose repr/str never include the secret, so a stray
log line or traceback cannot leak it.

The DB value was typed for that vault's host by an administrator. The secret file (``git_pat_<slug>``), the
per-vault variable (``GIT_PAT_<SLUG>``) and the global ``GIT_PAT`` carry no host of their own: they would be
handed to whatever host a vault's URL names, so they are only released to hosts listed in
``GIT_PAT_ALLOWED_HOSTS`` and fail closed when that list is absent.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from obsidian_share.core.slug import validate_slug

log = logging.getLogger(__name__)
DEFAULT_SECRETS_DIR = Path("/run/secrets")


@dataclass(frozen=True)
class Credential:
    source: str  # "secret" | "env" | "db"
    token: str = field(repr=False)

    def __str__(self) -> str:
        return f"Credential(source={self.source!r})"


def _read_secret(path: Path, secrets_dir: Path) -> str | None:
    """Read a secret file. Symlinks are fine as long as they stay inside the secrets directory:
    Kubernetes mounts secrets as ``name -> ..data/name`` links."""
    try:
        resolved = path.resolve()
        if secrets_dir.resolve() not in resolved.parents or not resolved.is_file():
            if path.is_symlink():
                log.warning("ignoring secret %s: it resolves outside the secrets directory", path.name)
            return None
        value = resolved.read_text(encoding="utf-8").strip()
    except OSError as exc:
        if path.exists() or path.is_symlink():
            log.warning("could not read secret %s: %s", path.name, exc.strerror or exc)
        return None
    return value or None


def _allowed_hosts(environ: Mapping[str, str]) -> frozenset[str]:
    raw = environ.get("GIT_PAT_ALLOWED_HOSTS", "")
    return frozenset(part.strip().lower() for part in raw.split(",") if part.strip())


def resolve_credential(
    slug: str,
    *,
    host: str | None = None,
    env: Mapping[str, str] | None = None,
    secrets_dir: Path = DEFAULT_SECRETS_DIR,
    db_value: str | None = None,
    db_host: str | None = None,
) -> Credential | None:
    """Return the highest-priority credential for ``slug``. The slug is validated FIRST so it
    can never steer the lookup to another file or environment variable."""
    slug = validate_slug(slug)
    environ = os.environ if env is None else env

    # An environment or secret-file token carries no host of its own, so it is released only to a host the operator
    # listed: checked HERE, where the token is used, not once when an address is saved (a token that appears later, or
    # an address changed by another route, would slip past a check made earlier).
    released = bool(host) and (host or "").lower() in _allowed_hosts(environ)
    secret = _read_secret(secrets_dir / f"git_pat_{slug}", secrets_dir) if released else None
    if secret:
        return Credential("secret", secret)
    scoped = environ.get(f"GIT_PAT_{slug.upper().replace('-', '_')}", "").strip() if released else ""
    if scoped:
        return Credential("env", scoped)
    global_token = environ.get("GIT_PAT", "").strip()
    if global_token and released:
        return Credential("env", global_token)
    # a token typed for one host is not handed to another (db_host None: it was typed without an address, which
    # update_source only keeps while the vault's source stays as it is)
    if db_value and db_value.strip() and (db_host is None or db_host.lower() == (host or "").lower()):
        return Credential("db", db_value.strip())
    return None
