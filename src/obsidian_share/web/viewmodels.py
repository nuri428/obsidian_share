"""Pure helpers that shape index data for templates."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from obsidian_share.vault.index import IndexSnapshot, NoteRecord, VaultIndex
from obsidian_share.vault.parser import scalar_text


@dataclass
class TreeNode:
    name: str
    path: str | None = None
    children: dict[str, TreeNode] = field(default_factory=dict)

    def sorted_children(self) -> list[TreeNode]:
        # folders first, then notes, each alphabetically
        return sorted(self.children.values(), key=lambda n: (n.path is not None, n.name.lower()))


MAX_TREE_DEPTH = 32  # the sidebar macro recurses per level: a path 400 folders deep must not break every page


def build_tree(records: list[NoteRecord]) -> TreeNode:
    root = TreeNode(name="")
    for rec in records:
        *folders, filename = rec.path.split("/")
        if len(folders) > MAX_TREE_DEPTH:
            continue  # still reachable by URL, search and links; just not listed in the sidebar
        node = root
        for folder in folders:
            node = node.children.setdefault(f"d:{folder}", TreeNode(name=folder))
        node.children[f"f:{filename}"] = TreeNode(name=rec.title, path=rec.path)
    return root


def display_tags(rec: NoteRecord, hidden: tuple[str, ...]) -> list[str]:
    hide = {h.lower() for h in hidden}
    return sorted(t for t in rec.parsed.tags if t.lower() not in hide and "/" not in t)


def note_meta(rec: NoteRecord) -> dict[str, Any]:
    fm = rec.parsed.frontmatter
    return {
        "author": scalar_text(fm.get("publisher")) or scalar_text(fm.get("author")),
        "date": scalar_text(fm.get("date")) or scalar_text(fm.get("created")),
        "description": scalar_text(fm.get("description")),
    }


def public_tree(index: IndexSnapshot | VaultIndex) -> TreeNode:
    return build_tree(index.records(public_only=True))
