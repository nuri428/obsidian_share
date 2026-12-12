"""Turn a ``VaultConfig`` into a directory on disk: adopt an existing clone or clone one.

Policy:

* a ``local`` path must be real (no symbolic links anywhere in it) and inside an allowed root,
  so a config value can never point the server at an arbitrary place on the machine
* an existing repository is NEVER overwritten: a different remote or a hostile config does not
  cause a re-clone, it makes the vault read-only with the reason recorded in the report
* a vault that cannot be synced safely is still served: reading files runs no git
"""

from __future__ import annotations

import logging
import os
import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from obsidian_share.sync.adopt import AdoptionReport, inspect_repo
from obsidian_share.sync.gitcmd import GitError, GitRunner
from obsidian_share.sync.repo import RemoteAuth
from obsidian_share.vault.config import VaultConfig

log = logging.getLogger(__name__)


class SourceError(Exception):
    """The vault cannot be loaded at all. The message is safe to show to an admin."""

    def __init__(self, public_message: str) -> None:
        super().__init__(public_message)
        self.public_message = public_message


@dataclass(frozen=True)
class ResolvedSource:
    root: Path
    report: AdoptionReport


def _resolve_local(config: VaultConfig, allowed_roots: Sequence[Path]) -> Path:
    assert config.local_path is not None
    given = Path(os.path.abspath(config.local_path))
    real = Path(os.path.realpath(config.local_path))
    if given != real:
        raise SourceError("the vault path must not contain symbolic links")
    roots = [Path(os.path.realpath(root)) for root in allowed_roots]
    if not any(root in real.parents for root in roots):
        raise SourceError("the vault path is outside the allowed directories")
    if not real.is_dir():
        raise SourceError("the vault directory does not exist")
    return real


def _clone(
    config: VaultConfig,
    url: str,
    dest: Path,
    runner: GitRunner,
    auth: RemoteAuth | None,
) -> None:
    created = not dest.exists()
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        runner.run(
            None,
            "clone", "--no-tags", "--no-recurse-submodules", "--template=",
            "--branch", config.branch, "--single-branch", "--", url, os.fspath(dest),
            credential=auth.credential if auth else None,
            pin_host=auth.host if auth else None,
        )
    except GitError as exc:
        log.warning("clone of vault %s failed: %s", config.slug, exc.detail or exc.public_message)
        if created and dest.exists():
            shutil.rmtree(dest, ignore_errors=True)  # only ever our own, just-created directory
        raise SourceError(f"could not clone the repository: {exc.public_message}") from None


def resolve_source(
    config: VaultConfig,
    *,
    data_dir: Path,
    allowed_roots: Sequence[Path],
    runner: GitRunner,
    url_validator: Callable[[str], str],
    auth: RemoteAuth | None,
) -> ResolvedSource:
    if config.source_type == "local":
        root = _resolve_local(config, allowed_roots)
        report = inspect_repo(runner, root, expected_remote=config.git_url, remote=config.remote)
        return ResolvedSource(root, report)

    assert config.git_url is not None
    try:
        url = url_validator(config.git_url)
    except ValueError as exc:
        raise SourceError(f"the repository URL is not acceptable: {exc}") from None
    dest = data_dir / "vaults" / config.slug  # the slug is validated: no traversal possible
    if not (dest.is_dir() and any(dest.iterdir())):
        _clone(config, url, dest, runner, auth)
    report = inspect_repo(runner, dest, expected_remote=url, remote=config.remote)
    return ResolvedSource(dest, report)
