"""Vault administration: every change is persisted to the database AND applied to the live registry.

Ordering rule: when a change needs a (re)built runtime, the runtime is built FIRST and the row is
written only if that succeeded. The reverse would leave a row that fails to load on every start.
Notes on disk are never deleted by any operation here.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select, update

from obsidian_share.admin.forms import CreateInput, FormError
from obsidian_share.admin.state import AdminState
from obsidian_share.db.mapping import row_to_config, rules_of, sync_of, write_rules, write_sync
from obsidian_share.db.models import Vault
from obsidian_share.db.session import rows_affected
from obsidian_share.mcp.notes import atomic_write
from obsidian_share.sync.gitcmd import host_of
from obsidian_share.sync.settings import SyncSettings
from obsidian_share.sync.stored_credential import seal
from obsidian_share.vault.config import VaultConfig
from obsidian_share.vault.paths import resolve_in_vault
from obsidian_share.vault.profiles import profile_for
from obsidian_share.vault.registry import VaultRegistry
from obsidian_share.vault.source import SourceError
from obsidian_share.vault.visibility import PublishRules

log = logging.getLogger(__name__)


class _ScaffoldConflictError(Exception):
    """A scaffold target appeared between the check and the write: the existing file must be left alone."""
_DUPLICATE = "같은 슬러그의 볼트가 이미 있거나, 다른 볼트의 디렉터리와 겹칩니다"


def _folder(path: Any) -> str:
    """The folder as the filesystem sees it (symlinks and ``..`` resolved), so the same folder spelled two ways is one."""
    try:
        return str(Path(path).resolve()) if path else ""
    except OSError:
        return str(path)


def _host_of(url: str | None) -> str | None:
    if not url:
        return None
    try:
        return host_of(url)
    except ValueError:
        return None


class VaultAdmin:
    def __init__(self, state: AdminState) -> None:
        if state.registry is None:
            raise RuntimeError("the admin console needs a VaultRegistry")
        self._state = state
        self.registry: VaultRegistry = state.registry

    # ---- reading ---------------------------------------------------------------------------
    def list_rows(self) -> list[Vault]:
        with self._state.sessions() as session:
            return list(session.scalars(select(Vault).order_by(Vault.slug)))

    def row(self, slug: str) -> Vault | None:
        with self._state.sessions() as session:
            return session.scalar(select(Vault).where(Vault.slug == slug))

    def config_of(self, row: Vault) -> tuple[VaultConfig, tuple[str, ...]]:
        return row_to_config(row, self._state.box)

    def _audit(self, actor: str, action: str, slug: str, ip: str, **detail: Any) -> None:
        self._state.audit.record(actor, action, target=slug, detail=detail or None, ip=ip)

    # ---- create ------------------------------------------------------------------------------
    async def create(self, data: CreateInput, *, actor: str, ip: str) -> str:
        """Create a vault. Returns the notice code for the page the administrator lands on."""
        profile = profile_for(data.kind)
        config = VaultConfig(
            slug=data.slug, name=data.name, source_type=data.source_type, local_path=data.local_path,
            git_url=data.git_url, branch=data.branch, credential_db_value=data.credential,
            credential_host=_host_of(data.git_url) if data.credential else None,
            bind_credential=bool(data.credential) and not data.git_url,
            rules=profile.default_rules(wiki_dir=data.wiki_dir, private_tags=data.private_tags),
            kind=data.kind, wiki_dir=data.wiki_dir,
        )
        try:
            await self.registry.add(config)
        except SourceError as exc:
            self.registry.forget_failure(data.slug)  # nothing was created: it must not linger as "could not load"
            raise FormError([exc.public_message]) from None
        except ValueError:
            raise FormError([_DUPLICATE]) from None
        try:
            built = self.registry.get(data.slug)  # its config knows the host a token typed without an address was bound to
            if built is not None:
                config = replace(config, credential_host=built.config.credential_host)
            await asyncio.to_thread(self._insert, config, data)
        except Exception:
            await self.registry.remove(data.slug)
            raise
        if data.is_default:
            await asyncio.to_thread(self._mark_default, data.slug)
            self.registry.set_default(data.slug)
        outcome = await self._scaffold(data) if data.scaffold else None
        self._audit(
            actor, "vault.created", data.slug, ip, source_type=data.source_type, credential=bool(data.credential),
            kind=data.kind, scaffold=outcome,
        )
        return "created" if outcome is None else f"created_{outcome}"

    async def _scaffold(self, data: CreateInput) -> str:
        """Write the starter template, but only into a vault the server may modify AND that has no notes:
        an existing vault must never be overwritten or mixed with template files."""
        runtime = self.registry.get(data.slug)
        if runtime is None or runtime.worker is None:
            return "scaffold_skipped_read_only"
        # a repository without its first commit: only if the remote has no history either (else the root commit made
        # here would be unrelated to it). Clone the remote instead.
        if runtime.repo is not None and not await asyncio.to_thread(self._has_commits, runtime):
            verdict = await asyncio.to_thread(runtime.worker.remote_has_history)
            if verdict is None:
                return "scaffold_skipped_remote_unknown"  # could not ask: unknown is not empty, so nothing is created
            if verdict:
                return "scaffold_skipped_not_empty"
        if any(record.path.lower() != "readme.md" for record in runtime.index.snapshot().records()):  # a fresh repo has one
            return "scaffold_skipped_not_empty"
        files = profile_for(data.kind).scaffold(wiki_dir=data.wiki_dir, private_tags=data.private_tags)
        # "no notes in the index" is not enough: a file the index skipped (too large, unreadable) or a path
        # that is not a note must not be overwritten (and then deleted by a failed attempt's rollback)
        if any(os.path.lexists(runtime.root / rel) for rel in files):
            return "scaffold_skipped_not_empty"
        written: list[str] = []
        made_dirs: list[Path] = []

        def write() -> None:
            # again, now under the vault's locks: the sync loop and the file watcher are already running, so
            # something may have appeared since the check above, and it must never be overwritten
            if any(os.path.lexists(runtime.root / rel) for rel in files):
                raise _ScaffoldConflictError
            for rel in files:
                parent = (runtime.root / rel).parent
                missing = [d for d in (parent, *parent.parents) if d != runtime.root and not d.exists() and runtime.root in d.parents]
                made_dirs.extend(missing)  # before the write: a write that fails halfway must not leave the folder
                atomic_write(runtime.root, rel, files[rel].encode("utf-8"))
                written.append(rel)

        def rollback() -> None:
            for rel in written:
                resolve_in_vault(runtime.root, rel).unlink(missing_ok=True)
            if runtime.repo is not None and written:
                try:
                    runtime.repo.unstage(list(files))  # our own `git add`: the index must look as before
                except Exception:
                    log.warning("vault %s: could not unstage the starter template", data.slug, exc_info=True)
            for directory in sorted(set(made_dirs), key=lambda d: len(d.parts), reverse=True):
                with contextlib.suppress(OSError):
                    directory.rmdir()  # only the empty folders this attempt created

        try:
            await asyncio.to_thread(runtime.commit, list(files), "chore: scaffold LLM wiki", write=write, rollback=rollback)
        except _ScaffoldConflictError:
            return "scaffold_skipped_not_empty"
        except Exception:
            log.exception("vault %s: could not write the starter template", data.slug)
            return "scaffold_failed"
        return "scaffolded"

    @staticmethod
    def _has_commits(runtime: Any) -> bool:
        try:
            runtime.repo.head()
        except Exception:  # noqa: BLE001 - an unborn branch (no first commit yet)
            return False
        return True

    def _insert(self, config: VaultConfig, data: CreateInput) -> None:
        row = Vault(
            slug=config.slug, name=config.name, source_type=config.source_type,
            local_path=str(config.local_path) if config.local_path else None, git_url=config.git_url,
            branch=config.branch, remote=config.remote, kind=config.kind, wiki_dir=config.wiki_dir,
            credential_enc=self._state.box.encrypt(seal(config.credential_host, data.credential)) if data.credential else None,
        )
        write_rules(row, config.rules)
        with self._state.sessions() as session:
            session.add(row)
            session.commit()

    # ---- rules / sync settings (operators may do these) -------------------------------------------------
    def update_rules(self, slug: str, rules: PublishRules, *, actor: str, ip: str) -> list[str]:
        with self._state.sessions() as session:
            row = session.scalar(select(Vault).where(Vault.slug == slug))
            if row is None:
                raise KeyError(slug)
            before = rules_of(row)
            write_rules(row, rules)
            session.commit()
        changed = [f for f in ("default_policy", "frontmatter_keys", "public_tags", "private_tags", "include_globs", "exclude_globs") if getattr(before, f) != getattr(rules, f)]
        if self.registry.get(slug) is not None:
            self.registry.set_rules(slug, rules)
        self._audit(actor, "vault.rules_updated", slug, ip, fields=changed)
        return changed

    def update_sync(self, slug: str, sync: SyncSettings, *, actor: str, ip: str) -> list[str]:
        with self._state.sessions() as session:
            row = session.scalar(select(Vault).where(Vault.slug == slug))
            if row is None:
                raise KeyError(slug)
            before = sync_of(row)
            write_sync(row, sync)
            session.commit()
        changed = [f for f in vars(sync) if getattr(before, f) != getattr(sync, f)]
        if self.registry.get(slug) is not None:
            self.registry.reconfigure(slug, sync)
        self._audit(actor, "vault.sync_updated", slug, ip, fields=changed)
        return changed

    # ---- source (admins only) ----------------------------------------------------------------------------
    async def update_source(
        self, slug: str, *, name: str, branch: str, git_url: str | None, local_path: Any,
        credential: str | None, clear_credential: bool, actor: str, ip: str,
    ) -> None:
        row = await asyncio.to_thread(self.row, slug)
        if row is None:
            raise KeyError(slug)
        old, warnings = self.config_of(row)
        # "no address" counts as a host of its own: clearing the address and entering another one in a second save must
        # not be a way around the protection below (A -> none -> B is two changes, and both are checked)
        host_changed = _host_of(old.git_url) != _host_of(git_url)
        # A stored token was given for ONE host. Pointing the vault at another host must not carry it along (a typo or a
        # hostile address would receive it at the very first connection test): the administrator enters one for the new host.
        # A token typed without an address (a local vault) has no host to compare: it stays only while the folder
        # stays, since a different folder may carry a different remote.
        folder_changed = old.source_type == "local" and local_path is not None and _folder(local_path) != _folder(old.local_path)
        stale = host_changed or folder_changed
        inherited = None if stale else old.credential_db_value
        new_credential = None if clear_credential else (credential or inherited)
        # ... and it must leave the DATABASE too: left there, the next restart would load it and send it to the new host
        clear_credential = clear_credential or (stale and not credential)
        new = replace(
            old, name=name, branch=branch, git_url=git_url,
            local_path=local_path if old.source_type == "local" else old.local_path,
            credential_db_value=new_credential,
            credential_host=_host_of(git_url) if credential else (None if new_credential is None else old.credential_host),
            bind_credential=bool(credential) and not git_url,
        )
        # A token typed just now for a vault without an address still has to be bound to the folder's remote, which only a
        # rebuild can read: so typing the SAME token again (how an unbound one gets its host back) rebuilds too.
        source_changed = new.bind_credential or (new.local_path, new.git_url, new.branch, new.credential_db_value, new.credential_host) != (
            old.local_path, old.git_url, old.branch, old.credential_db_value, old.credential_host
        )
        if new.git_url and (new.git_url != old.git_url or new.branch != old.branch):
            ok, message = await asyncio.to_thread(self.registry.test_connection, new, new.git_url, new.branch)
            if not ok:
                if host_changed and not credential:
                    message += " (저장된 접근 토큰은 다른 호스트로 보내지 않습니다. 이 주소의 접근 토큰을 함께 입력하세요)"
                raise FormError([message])
            runtime = self.registry.get(slug)
            if old.git_url and new.git_url != old.git_url and runtime is not None and runtime.repo is not None:
                # the clone on disk still points at the old address: without this the vault would turn read-only
                await asyncio.to_thread(runtime.repo.set_remote_url, new.git_url)
        if source_changed or self.registry.get(slug) is None:
            try:
                await self.registry.replace(new, () if credential or clear_credential else warnings)
            except SourceError as exc:
                raise FormError([exc.public_message]) from None
            except ValueError:
                raise FormError([_DUPLICATE]) from None
            if await asyncio.to_thread(self.row, slug) is None:
                # the vault was deleted while we were rebuilding it: do not leave a runtime without a row
                await self.registry.remove(slug)
                raise KeyError(slug)
        elif new.name != old.name:
            self.registry.rename(slug, new.name)
        runtime_now = self.registry.get(slug)
        typed_host = _host_of(git_url) or (runtime_now.config.credential_host if runtime_now is not None else None)
        await asyncio.to_thread(self._write_source, slug, new, credential, clear_credential, typed_host)
        fields = [f for f, a, b in (("name", new.name, old.name), ("branch", new.branch, old.branch), ("git_url", new.git_url, old.git_url), ("local_path", new.local_path, old.local_path)) if a != b]
        self._audit(actor, "vault.source_updated", slug, ip, fields=fields, credential="set" if credential else "cleared" if clear_credential else None)

    def _write_source(self, slug: str, config: VaultConfig, credential: str | None, clear: bool, host: str | None) -> None:
        with self._state.sessions() as session:
            row = session.scalar(select(Vault).where(Vault.slug == slug))
            if row is None:
                return
            row.name, row.branch, row.git_url = config.name, config.branch, config.git_url
            row.local_path = str(config.local_path) if config.local_path else None
            if clear:
                row.credential_enc = None
            elif credential:
                row.credential_enc = self._state.box.encrypt(seal(host, credential))
            session.commit()

    # ---- enable / default / delete / sync ------------------------------------------------------------------------
    async def set_enabled(self, slug: str, enabled: bool, *, actor: str, ip: str) -> None:
        def write() -> bool:
            with self._state.sessions() as session:
                result = session.execute(update(Vault).where(Vault.slug == slug).values(enabled=enabled))
                session.commit()
                return bool(rows_affected(result))

        if not await asyncio.to_thread(write):
            raise KeyError(slug)
        if self.registry.get(slug) is not None:
            await self.registry.set_enabled(slug, enabled)
        self._audit(actor, "vault.enabled" if enabled else "vault.disabled", slug, ip)

    def _mark_default(self, slug: str) -> None:
        with self._state.sessions() as session:
            session.execute(update(Vault).values(is_default=False))
            session.execute(update(Vault).where(Vault.slug == slug).values(is_default=True))
            session.commit()

    async def set_default(self, slug: str, *, actor: str, ip: str) -> None:
        if await asyncio.to_thread(self.row, slug) is None:
            raise KeyError(slug)
        await asyncio.to_thread(self._mark_default, slug)
        self.registry.set_default(slug)
        self._audit(actor, "vault.default_set", slug, ip)

    async def delete(self, slug: str, confirm: str, *, actor: str, ip: str) -> None:
        if confirm != slug:
            raise FormError(["삭제하려면 확인란에 볼트의 슬러그를 정확히 입력하세요"])

        def drop() -> bool:
            with self._state.sessions() as session:
                result = session.execute(delete(Vault).where(Vault.slug == slug))
                session.commit()
                return bool(rows_affected(result))

        # row first, runtime second: a concurrent source change that re-checks the row then sees it gone
        removed = await asyncio.to_thread(drop)
        await self.registry.remove(slug)
        if not removed:
            raise KeyError(slug)
        self._audit(actor, "vault.deleted", slug, ip)

    async def sync_now(self, slug: str, *, actor: str, ip: str) -> str:
        runtime = self.registry.get(slug)
        if runtime is None:
            row = await asyncio.to_thread(self.row, slug)
            if row is None or slug not in self.registry.failures():
                raise KeyError(slug)
            # it is in the database but could not be loaded (a missing directory, an unreachable clone source):
            # try again now, so fixing the cause does not need a server restart
            config, warnings = self.config_of(row)
            try:
                await self.registry.add(config, warnings)
            except SourceError:
                return "reload_failed"
            self._audit(actor, "vault.reloaded", slug, ip)
            return "reloaded"
        if runtime.worker is None:
            return "read_only"
        self._audit(actor, "vault.sync_requested", slug, ip)
        if runtime.loop is not None and runtime.task is not None and not runtime.task.done():
            runtime.kick()
            return "kicked"
        await asyncio.to_thread(runtime.worker.sync_once)
        return "synced"

    async def test_connection(self, slug: str, url: str, *, actor: str, ip: str) -> tuple[bool, str]:
        row = await asyncio.to_thread(self.row, slug)
        if row is None:
            raise KeyError(slug)
        config, _ = self.config_of(row)
        ok, message = await asyncio.to_thread(self.registry.test_connection, config, url or config.git_url or "")
        self._audit(actor, "vault.connection_tested", slug, ip, ok=ok)
        return ok, message
