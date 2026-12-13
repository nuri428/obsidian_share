"""The product version, and a fingerprint of what the site renders (templates and static files)."""

from __future__ import annotations

import hashlib
from importlib import metadata
from pathlib import Path

try:
    PRODUCT_VERSION = metadata.version("obsidian-share")
except metadata.PackageNotFoundError:  # running from a source tree that was never installed
    PRODUCT_VERSION = "0+unknown"


def render_fingerprint(root: Path | None = None) -> str:
    """Changes whenever a template or a static file does: part of every page's ETag, so a deployment that changes
    the markup can never be answered with a 304 for the old one."""
    root = root or Path(__file__).resolve().parent.parent
    digest = hashlib.sha256(PRODUCT_VERSION.encode())
    for folder in ("templates", "static"):
        for path in sorted((root / folder).rglob("*")):
            if path.is_file():
                digest.update(path.relative_to(root).as_posix().encode())
                digest.update(path.read_bytes())
    return digest.hexdigest()[:16]
