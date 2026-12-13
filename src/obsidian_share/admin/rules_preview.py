""""What would change if I saved these publish rules?" (computed on a snapshot, nothing persisted)."""

from __future__ import annotations

from dataclasses import dataclass

from obsidian_share.vault.index import IndexSnapshot, visibility_of
from obsidian_share.vault.visibility import PublishRules, Visibility

MAX_LISTED = 200


@dataclass(frozen=True)
class PreviewRow:
    path: str
    title: str
    before: Visibility
    after: Visibility


@dataclass(frozen=True)
class RulesPreview:
    total: int
    public_after: int
    to_public: tuple[PreviewRow, ...]
    to_private: tuple[PreviewRow, ...]
    truncated: bool


def preview_rules(snapshot: IndexSnapshot, rules: PublishRules) -> RulesPreview:
    to_public: list[PreviewRow] = []
    to_private: list[PreviewRow] = []
    public_after = 0
    records = snapshot.records(public_only=False)
    for record in records:
        after = visibility_of(record.path, record.parsed, rules, record.readonly_reason)
        public_after += after.public
        if after.public != record.visibility.public:
            row = PreviewRow(record.path, record.title, record.visibility, after)
            (to_public if after.public else to_private).append(row)
    truncated = len(to_public) > MAX_LISTED or len(to_private) > MAX_LISTED
    return RulesPreview(len(records), public_after, tuple(to_public[:MAX_LISTED]), tuple(to_private[:MAX_LISTED]), truncated)
