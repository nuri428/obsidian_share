"""Git credential lookup: Docker secret file > environment > value stored in the DB.

Tokens are wrapped in a ``Credential`` whose repr/str never include the secret, so a stray
log line or traceback cannot leak it.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from obsidian_share.core.slug import validate_slug

DEFAULT_SECRETS_DIR = Path("/run/secrets")


@dataclass(frozen=True)
class Credential:
    source: str  # "secret" | "env" | "db"
    token: str = field(repr=False)

    def __str__(self) -> str:
        return f"Credential(source={self.source!r})"


def _read_secret(path: Path) -> str | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def resolve_credential(
    slug: str,
    *,
    env: Mapping[str, str] | None = None,
    secrets_dir: Path = DEFAULT_SECRETS_DIR,
    db_value: str | None = None,
) -> Credential | None:
    """Return the highest-priority credential for ``slug``. The slug is validated FIRST so it
    can never steer the lookup to another file or environment variable."""
    slug = validate_slug(slug)
    environ = os.environ if env is None else env

    secret = _read_secret(secrets_dir / f"git_pat_{slug}")
    if secret:
        return Credential("secret", secret)
    for name in (f"GIT_PAT_{slug.upper().replace('-', '_')}", "GIT_PAT"):
        value = environ.get(name, "").strip()
        if value:
            return Credential("env", value)
    if db_value and db_value.strip():
        return Credential("db", db_value.strip())
    return None
