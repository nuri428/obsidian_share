"""VaultRegistry: loads vaults from configs and swaps them atomically.

``_runtimes`` is an immutable mapping replaced as a whole (copy-on-write), so request threads
read it without locks and can never observe a half-updated registry.

Mutations of one slug (add / replace / remove) are serialised by a per-slug ``asyncio.Lock`` and,
for the blocking build, by a reservation, so concurrent calls cannot interleave into an orphan
runtime with a running loop, nor race two ``git clone`` into the same directory. A vault being
replaced is served from the new runtime the instant it is swapped in; the old one is stopped (its
loop ends and its handle refuses commits) BEFORE the new loop starts, and both share one operation
lock per working tree.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import MappingProxyType

from obsidian_share.sync.credentials import DEFAULT_SECRETS_DIR, resolve_credential
from obsidian_share.sync.gitcmd import GitRunner, host_of, validate_remote_url
from obsidian_share.sync.repo import GitRepo, RemoteAuth
from obsidian_share.sync.settings import SyncSettings
from obsidian_share.sync.worker import SyncWorker
from obsidian_share.vault.config import VaultConfig
from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.runtime import RuntimeStatus, VaultRuntime
from obsidian_share.vault.source import SourceError, resolve_source

log = logging.getLogger(__name__)
SYNC_THREADS = 8


def _overlaps(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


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
        sync_threads: int = SYNC_THREADS,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._allowed_roots = [Path(root) for root in allowed_roots]
        self._runner_factory = runner_factory or (lambda slug: GitRunner(home=self._data_dir / "git" / slug))
        self._url_validator = url_validator
        self._secrets_dir = secrets_dir
        self._env = env
        self._configured_default = default_slug
        self._sync_threads = sync_threads
        self._runtimes: Mapping[str, VaultRuntime] = MappingProxyType({})
        self._failures: dict[str, str] = {}
        self._building: set[str] = set()
        self._slug_locks: dict[str, asyncio.Lock] = {}
        self._lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._started = False

    # ---- credentials -------------------------------------------------------------
    def auth_for(self, config: VaultConfig, url: str | None) -> RemoteAuth | None:
        """Credential pinned to the host of ``url``. Only https remotes use tokens (ssh uses keys).

        ``url`` must be a value fixed at adoption/clone time (never the live ``.git/config``), or
        the pin would follow whatever an attacker writes there.
        """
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
        with self._lock:
            if config.slug in self._building:
                raise ValueError(f"vault '{config.slug}' is already being loaded")
            self._building.add(config.slug)
        try:
            runtime = self._build(config)
        except SourceError as exc:
            self._failures[config.slug] = exc.public_message
            raise
        finally:
            with self._lock:
                self._building.discard(config.slug)
        self._failures.pop(config.slug, None)
        return runtime

    def _build(self, config: VaultConfig) -> VaultRuntime:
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
        blocking = source.report.blocking
        if blocking:
            log.warning("vault %s is read-only: %s", config.slug, "; ".join(blocking))
            index = VaultIndex.build(source.root, config.rules)
            return VaultRuntime(config, source.root, index, None, None, source.report.warnings, "; ".join(blocking))

        # The remote recorded NOW is the only one credentials may ever be released to, and any later
        # change of it in .git/config makes preflight refuse to run (hostile_config).
        pinned_remote = config.git_url or source.report.remote_url
        repo = GitRepo(
            runner, source.root, branch=config.branch, remote=config.remote,
            expected_remote=pinned_remote, url_validator=self._url_validator, sync_settings=config.sync,
        )
        head = repo.head() if (source.root / ".git").is_dir() else None  # read BEFORE building the index
        index = VaultIndex.build(source.root, config.rules)
        worker = SyncWorker(
            repo, index, config.sync,
            auth=lambda: self.auth_for(config, pinned_remote),
            label=config.slug,
            last_head=head,
        )
        return VaultRuntime(config, source.root, index, repo, worker, source.report.warnings)

    # ---- registration ----------------------------------------------------------------
    def _check_free(self, config: VaultConfig) -> None:
        if config.slug in self._runtimes:
            raise ValueError(f"vault '{config.slug}' already exists")

    def register(self, runtime: VaultRuntime) -> VaultRuntime:
        with self._lock:
            slug = runtime.config.slug
            if slug in self._runtimes:
                raise ValueError(f"vault '{slug}' already exists")
            root = Path(os.path.realpath(runtime.root))
            for other in self._runtimes.values():
                if _overlaps(root, Path(os.path.realpath(other.root))):
                    raise ValueError(f"vault '{slug}' would overlap the directory of vault '{other.config.slug}'")
            self._runtimes = MappingProxyType({**self._runtimes, slug: runtime})
        return runtime

    def add_blocking(self, config: VaultConfig) -> VaultRuntime:
        self._check_free(config)
        runtime = self.register(self.build(config))
        if self._started:
            runtime.start(self._executor)
        return runtime

    def _slug_lock(self, slug: str) -> asyncio.Lock:
        return self._slug_locks.setdefault(slug, asyncio.Lock())

    async def add(self, config: VaultConfig) -> VaultRuntime:
        async with self._slug_lock(config.slug):
            self._check_free(config)
            runtime = self.register(await asyncio.to_thread(self.build, config))
            if self._started:
                runtime.start(self._executor)
            return runtime

    async def replace(self, config: VaultConfig) -> VaultRuntime:
        """Rebuild a vault and swap it in atomically (hot reload after a SOURCE change; use
        ``reconfigure`` for sync settings, which does not rebuild the index)."""
        async with self._slug_lock(config.slug):
            new = await asyncio.to_thread(self.build, config)
            with self._lock:
                old = self._runtimes.get(config.slug)
                self._runtimes = MappingProxyType({**self._runtimes, config.slug: new})
            try:
                if old is not None:
                    await old.stop()
            finally:
                if self._started and self._runtimes.get(config.slug) is new:
                    new.start(self._executor)
            return new

    async def remove(self, slug: str) -> None:
        async with self._slug_lock(slug):
            with self._lock:
                old = self._runtimes.get(slug)
                self._runtimes = MappingProxyType({k: v for k, v in self._runtimes.items() if k != slug})
            if old is not None:
                await old.stop()

    def reconfigure(self, slug: str, sync: SyncSettings) -> None:
        """Hot-reload sync settings (interval, owner, retries) without touching the index."""
        runtime = self._runtimes.get(slug)
        if runtime is None:
            raise KeyError(slug)
        runtime.reconfigure(sync)

    # ---- reading -------------------------------------------------------------------
    def get(self, slug: str | None) -> VaultRuntime | None:
        return self._runtimes.get(slug) if slug else None

    def runtimes(self) -> list[VaultRuntime]:
        return list(self._runtimes.values())

    def failures(self) -> dict[str, str]:
        """Vaults that could not be loaded at all, with the admin-safe reason (for the dashboard)."""
        return dict(self._failures)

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
        self._executor = ThreadPoolExecutor(max_workers=self._sync_threads, thread_name_prefix="vault-sync")
        for runtime in self._runtimes.values():
            try:
                runtime.start(self._executor)
            except Exception:
                log.exception("vault %s: could not start its sync loop", runtime.config.slug)

    async def stop(self) -> None:
        self._started = False
        runtimes = list(self._runtimes.values())
        results = await asyncio.gather(*(r.stop() for r in runtimes), return_exceptions=True)
        for runtime, result in zip(runtimes, results, strict=True):
            if isinstance(result, BaseException):
                log.error("vault %s: stop failed: %r", runtime.config.slug, result)
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None
