"""Vault slug validation.

A slug ends up in URLs (/v/{slug}), file paths (/data/vaults/{slug}, /run/secrets/git_pat_{slug})
and environment variable names (GIT_PAT_{SLUG}), so it must be a strict, boring identifier.
"""

from __future__ import annotations

import re

_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
RESERVED_SLUGS = frozenset({"admin", "mcp", "hooks", "v", "static", "api", "n", "assets", "healthz"})


class SlugError(ValueError):
    """Raised when a vault slug is malformed or reserved."""


def validate_slug(slug: str) -> str:
    if not isinstance(slug, str) or not _SLUG.fullmatch(slug):
        raise SlugError("slug must match [a-z0-9][a-z0-9-]{0,40}")
    if slug in RESERVED_SLUGS:
        raise SlugError(f"slug '{slug}' is reserved")
    return slug
