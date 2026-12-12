"""VaultRegistry: loads vaults from configs and swaps them atomically.

``_runtimes`` is an immutable mapping replaced as a whole (copy-on-write), so request threads
read it without locks and can never observe a half-updated registry. A vault being replaced is
served from the new runtime the instant it is swapped in; the old one's sync loop is stopped
BEFORE the new loop starts so two workers never run on one working tree.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import MappingProxyType

from obsidian_share.sync.credentials import DEFAULT_SECRETS_DIR, resolve_credential
from obsidian_share.sync.gitcmd import GitRunner, host_of, validate_remote_url
from obsidian_share.sync.repo import GitRepo, RemoteAuth
from obsidian_share.sync.worker import SyncWorker
from obsidian_share.vault.config import VaultConfig
from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.runtime import RuntimeStatus, VaultRuntime
from obsidian_share.vault.source import resolve_source

log = logging.getLogger(__name__)


class VaultRegistry:
    def __init__(
        self,
        *,
        data_dir: Path,
        allowed_roots: Sequence[Path],
        runner_factory: Callable[[str], GitRunner] | None = None,
        url_validator: Callable[[str], str] = validate_remote_url,
        secrets_dir: Path = DEFAULT_SECRETS_DIR,
        env: Mapping[str, str] | None = None,
        default_slug: str | None = None,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._allowed_roots = [Path(root) for root in allowed_roots]
        self._runner_factory = runner_factory or (lambda slug: GitRunner(home=self._data_dir / "git" / slug))
        self._url_validator = url_validator
        self._secrets_dir = secrets_dir
        self._env = env
        self._configured_default = default_slug
        self._runtimes: Mapping[str, VaultRuntime] = MappingProxyType({})
        self._lock = threading.Lock()
        self._started = False

    # ---- credentials -------------------------------------------------------------
    def auth_for(self, config: VaultConfig, url: str | None) -> RemoteAuth | None:
        """Credential pinned to the remote's host. Only https remotes use tokens (ssh uses keys)."""
        if not url or not url.lower().startswith("https://"):
            return None
        try:
            host = host_of(url)
        except ValueError:
            return None
        credential = resolve_credential(
            config.slug, host=host, env=self._env, secrets_dir=self._secrets_dir,
            db_value=config.credential_db_value,
        )
        return RemoteAuth(credential, host) if credential else None

    # ---- building ------------------------------------------------------------------
    def build(self, config: VaultConfig) -> VaultRuntime:
        """Blocking: may clone and always builds the index. Raises SourceError if the vault
        cannot be loaded at all; otherwise returns a runtime (possibly read-only)."""
        runner = self._runner_factory(config.slug)
        clone_auth = self.auth_for(config, config.git_url) if config.source_type == "clone" else None
        source = resolve_source(
            config,
            data_dir=self._data_dir,
            allowed_roots=self._allowed_roots,
            runner=runner,
            url_validator=self._url_validator,
            auth=clone_auth,
        )
        index = VaultIndex.build(source.root, config.rules)
        blocking = source.report.blocking
        if blocking:
            log.warning("vault %s is read-only: %s", config.slug, "; ".join(blocking))
            return VaultRuntime(
                config, source.root, index, None, None, source.report.warnings, "; ".join(blocking)
            )
        repo = GitRepo(
            runner, source.root, branch=config.branch, remote=config.remote,
            expected_remote=config.git_url, url_validator=self._url_validator,
        )
        worker = SyncWorker(
            repo, index, config.sync,
            auth=lambda: self.auth_for(config, repo.remote_url() or config.git_url),
            label=config.slug,
        )
        return VaultRuntime(config, source.root, index, repo, worker, source.report.warnings)

    # ---- registration ----------------------------------------------------------------
    def register(self, runtime: VaultRuntime) -> VaultRuntime:
        with self._lock:
            if runtime.config.slug in self._runtimes:
                raise ValueError(f"vault '{runtime.config.slug}' already exists")
            self._runtimes = MappingProxyType({**self._runtimes, runtime.config.slug: runtime})
        return runtime

    def add_blocking(self, config: VaultConfig) -> VaultRuntime:
        runtime = self.register(self.build(config))
        if self._started:
            runtime.start()
        return runtime

    async def add(self, config: VaultConfig) -> VaultRuntime:
        runtime = await asyncio.to_thread(self.build, config)
        self.register(runtime)
        if self._started:
            runtime.start()
        return runtime

    async def replace(self, config: VaultConfig) -> VaultRuntime:
        """Rebuild a vault and swap it in atomically (hot reload after a settings change)."""
        new = await asyncio.to_thread(self.build, config)
        with self._lock:
            old = self._runtimes.get(config.slug)
            self._runtimes = MappingProxyType({**self._runtimes, config.slug: new})
        if old is not None:
            await old.stop()
        if self._started:
            new.start()
        return new

    async def remove(self, slug: str) -> None:
        with self._lock:
            old = self._runtimes.get(slug)
            remaining = {k: v for k, v in self._runtimes.items() if k != slug}
            self._runtimes = MappingProxyType(remaining)
        if old is not None:
            await old.stop()

    # ---- reading -------------------------------------------------------------------
    def get(self, slug: str | None) -> VaultRuntime | None:
        return self._runtimes.get(slug) if slug else None

    def runtimes(self) -> list[VaultRuntime]:
        return list(self._runtimes.values())

    @property
    def default_slug(self) -> str | None:
        enabled = [r for r in self._runtimes.values() if r.config.enabled]
        if self._configured_default and any(r.config.slug == self._configured_default for r in enabled):
            return self._configured_default
        return enabled[0].config.slug if enabled else None

    def status(self) -> list[RuntimeStatus]:
        return [runtime.status() for runtime in self._runtimes.values()]

    # ---- lifecycle (app lifespan) -----------------------------------------------------
    async def start(self) -> None:
        self._started = True
        for runtime in self._runtimes.values():
            runtime.start()

    async def stop(self) -> None:
        self._started = False
        await asyncio.gather(*(runtime.stop() for runtime in self._runtimes.values()))
