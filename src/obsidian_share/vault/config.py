"""Static configuration of one vault (what the admin console will persist in the DB)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from obsidian_share.core.slug import validate_slug
from obsidian_share.sync.repo import validate_branch
from obsidian_share.sync.settings import SyncSettings
from obsidian_share.vault.profiles import DEFAULT_WIKI_DIR, profile_for, validate_wiki_dir
from obsidian_share.vault.visibility import PublishRules

SOURCE_TYPES = ("local", "clone")


@dataclass(frozen=True)
class VaultConfig:
    slug: str
    name: str
    source_type: str = "local"  # local: adopt an existing directory; clone: clone git_url
    local_path: Path | None = None
    git_url: str | None = None
    branch: str = "main"
    remote: str = "origin"
    enabled: bool = True
    auto_sync: bool = True  # False: commits still work, but no background loop runs
    rules: PublishRules = field(default_factory=PublishRules)
    sync: SyncSettings = field(default_factory=SyncSettings)
    credential_db_value: str | None = field(default=None, repr=False)
    credential_host: str | None = None  # the host that token was typed for (None: not known: the token is not used)
    bind_credential: bool = False  # a token typed just now for a vault without an address: bind it to the folder's remote
    kind: str = "obsidian"  # see vault/profiles.py
    wiki_dir: str = DEFAULT_WIKI_DIR  # the folder an llm_wiki publishes

    def __post_init__(self) -> None:
        validate_slug(self.slug)
        profile_for(self.kind)
        validate_wiki_dir(self.wiki_dir)
        validate_branch(self.branch)
        if self.source_type not in SOURCE_TYPES:
            raise ValueError(f"source_type must be one of {SOURCE_TYPES}")
        if self.source_type == "local" and self.local_path is None:
            raise ValueError("a local vault needs local_path")
        if self.source_type == "clone" and not self.git_url:
            raise ValueError("a cloned vault needs git_url")
