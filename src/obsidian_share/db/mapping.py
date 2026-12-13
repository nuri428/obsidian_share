"""Conversion between ``Vault`` rows and ``VaultConfig`` / ``PublishRules`` / ``SyncSettings``."""

from __future__ import annotations

from pathlib import Path

from obsidian_share.core.crypto import SecretBox, SecretBoxError
from obsidian_share.db.models import Vault
from obsidian_share.sync.gitcmd import host_of
from obsidian_share.sync.settings import SyncSettings
from obsidian_share.sync.stored_credential import unseal
from obsidian_share.vault.config import VaultConfig
from obsidian_share.vault.profiles import profile_for
from obsidian_share.vault.visibility import PublishRules

CREDENTIAL_UNREADABLE = "저장된 접근 토큰을 복호화할 수 없습니다 (SECRET_KEY가 바뀌었을 수 있습니다). 토큰을 다시 입력하세요"


def rules_of(row: Vault) -> PublishRules:
    return PublishRules(
        default_policy=row.default_policy,  # type: ignore[arg-type]
        frontmatter_keys=tuple(row.frontmatter_keys),
        public_tags=tuple(row.public_tags),
        private_tags=tuple(row.private_tags),
        include_globs=tuple(row.include_globs),
        exclude_globs=tuple(row.exclude_globs),
        scope=profile_for(row.kind).folder_scope(row.wiki_dir),
    )


def sync_of(row: Vault) -> SyncSettings:
    return SyncSettings(
        pull_interval=row.pull_interval,
        push_debounce=row.push_debounce,
        auto_push=row.auto_push,
        sync_owner=row.sync_owner,
        max_push_attempts=row.max_push_attempts,
        retry_backoff=row.retry_backoff,
        max_delete_ratio=row.max_delete_ratio,
        min_files_for_delete_guard=row.min_files_for_delete_guard,
        watch_external=row.watch_external,
    )


def _host_or_none(url: str) -> str | None:
    try:
        return host_of(url)
    except ValueError:
        return None


def row_to_config(row: Vault, box: SecretBox) -> tuple[VaultConfig, tuple[str, ...]]:
    """Build the runtime config. A credential that cannot be decrypted is dropped (the vault still
    loads, and works for public remotes) and reported as a warning instead of crashing startup."""
    credential: str | None = None
    credential_host: str | None = None
    warnings: tuple[str, ...] = ()
    if row.credential_enc:
        try:
            credential_host, credential = unseal(box.decrypt(row.credential_enc))
            if credential_host is None and row.git_url:  # stored before the host was recorded: it was for this address
                credential_host = _host_or_none(row.git_url)
        except SecretBoxError:
            warnings = (CREDENTIAL_UNREADABLE,)
    config = VaultConfig(
        slug=row.slug,
        name=row.name,
        source_type=row.source_type,
        local_path=Path(row.local_path) if row.local_path else None,
        git_url=row.git_url,
        branch=row.branch,
        remote=row.remote,
        enabled=row.enabled,
        auto_sync=row.auto_sync,
        rules=rules_of(row),
        sync=sync_of(row),
        credential_db_value=credential,
        credential_host=credential_host,
        kind=row.kind,
        wiki_dir=row.wiki_dir,
    )
    return config, warnings


def write_rules(row: Vault, rules: PublishRules) -> None:
    row.default_policy = rules.default_policy
    row.frontmatter_keys = list(rules.frontmatter_keys)
    row.public_tags = list(rules.public_tags)
    row.private_tags = list(rules.private_tags)
    row.include_globs = list(rules.include_globs)
    row.exclude_globs = list(rules.exclude_globs)


def write_sync(row: Vault, sync: SyncSettings) -> None:
    row.pull_interval = sync.pull_interval
    row.push_debounce = sync.push_debounce
    row.auto_push = sync.auto_push
    row.sync_owner = sync.sync_owner
    row.max_push_attempts = sync.max_push_attempts
    row.retry_backoff = sync.retry_backoff
    row.max_delete_ratio = sync.max_delete_ratio
    row.min_files_for_delete_guard = sync.min_files_for_delete_guard
    row.watch_external = sync.watch_external
