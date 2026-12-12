"""In-memory index of a vault: link resolution, backlinks, graph and search.

The index always holds *every* note. Anonymous web queries pass ``public_only=True`` so
the same structure serves both the public site and the authenticated MCP surface.
"""

from __future__ import annotations

import hashlib
import unicodedata
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any

from obsidian_share.vault.parser import ParsedNote, parse_note
from obsidian_share.vault.paths import BLOCKED_SEGMENTS
from obsidian_share.vault.visibility import PublishRules, Visibility, evaluate

SNIPPET_RADIUS = 60


@dataclass(frozen=True)
class NoteRecord:
    path: str
    title: str
    text: str
    parsed: ParsedNote
    visibility: Visibility
    sha: str
    mtime: float
    size: int

    @property
    def stem(self) -> str:
        return PurePosixPath(self.path).stem


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _snippet(text: str, needle: str) -> str:
    pos = text.lower().find(needle.lower())
    if pos < 0:
        return text[: SNIPPET_RADIUS * 2].replace("\n", " ").strip()
    start = max(0, pos - SNIPPET_RADIUS)
    end = min(len(text), pos + len(needle) + SNIPPET_RADIUS)
    return text[start:end].replace("\n", " ").strip()


class VaultIndex:
    def __init__(self, root: Path, rules: PublishRules) -> None:
        self.root = root
        self.rules = rules
        self._records: dict[str, NoteRecord] = {}

    # ---- construction / mutation -------------------------------------------------
    @classmethod
    def build(cls, root: Path, rules: PublishRules) -> VaultIndex:
        index = cls(root, rules)
        for file in sorted(root.rglob("*.md")):
            rel = unicodedata.normalize("NFC", file.relative_to(root).as_posix())
            if any(part in BLOCKED_SEGMENTS for part in rel.split("/")):
                continue
            index._load(file, rel)
        return index

    def _load(self, file: Path, rel: str) -> None:
        text = file.read_text(encoding="utf-8", errors="replace")
        parsed = parse_note(text)
        stat = file.stat()
        self._records[rel] = NoteRecord(
            path=rel,
            title=parsed.title(PurePosixPath(rel).stem),
            text=text,
            parsed=parsed,
            visibility=evaluate(rel, parsed, self.rules),
            sha=_sha(text),
            mtime=stat.st_mtime,
            size=stat.st_size,
        )

    def update_file(self, rel: str) -> None:
        file = self._disk_path(rel)
        if file is None:
            self._records.pop(rel, None)
            return
        self._load(file, rel)

    def remove_file(self, rel: str) -> None:
        self._records.pop(rel, None)

    def set_rules(self, rules: PublishRules) -> None:
        self.rules = rules
        self._records = {
            path: replace(rec, visibility=evaluate(path, rec.parsed, rules))
            for path, rec in self._records.items()
        }

    def _disk_path(self, rel: str) -> Path | None:
        direct = self.root / rel
        if direct.is_file():
            return direct
        nfd = self.root / unicodedata.normalize("NFD", rel)
        return nfd if nfd.is_file() else None

    # ---- lookup ------------------------------------------------------------------
    def paths(self) -> list[str]:
        return sorted(self._records)

    def get(self, rel: str) -> NoteRecord | None:
        return self._records.get(rel)

    def records(self, *, public_only: bool = False) -> list[NoteRecord]:
        recs = (self._records[p] for p in sorted(self._records))
        return [r for r in recs if r.visibility.public] if public_only else list(recs)

    def resolve_link(self, target: str) -> str | None:
        """Resolve a wikilink target the way Obsidian does: path, then name, then alias."""
        wanted = unicodedata.normalize("NFC", target.strip())
        wanted_md = wanted if wanted.lower().endswith(".md") else f"{wanted}.md"
        lowered = wanted_md.lower()
        for path in self._records:
            if path.lower() == lowered:
                return path
        by_name = sorted(
            (p for p, r in self._records.items() if r.stem.lower() == wanted.lower()),
            key=lambda p: (p.count("/"), p),
        )
        if by_name:
            return by_name[0]
        for path in sorted(self._records, key=lambda p: (p.count("/"), p)):
            if wanted.lower() in (a.lower() for a in self._records[path].parsed.aliases):
                return path
        return None

    def outlinks(self, path: str) -> list[str]:
        rec = self._records.get(path)
        if rec is None:
            return []
        seen: dict[str, None] = {}
        for link in rec.parsed.links:
            resolved = self.resolve_link(link.target)
            if resolved and resolved != path:
                seen.setdefault(resolved)
        return list(seen)

    def backlinks(self, path: str, *, public_only: bool = False) -> list[str]:
        result = [
            other
            for other in sorted(self._records)
            if other != path and path in self.outlinks(other)
        ]
        if public_only:
            result = [p for p in result if self._records[p].visibility.public]
        return result

    # ---- graph -------------------------------------------------------------------
    def graph(self, *, public_only: bool) -> dict[str, list[dict[str, Any]]]:
        records = self.records(public_only=public_only)
        visible = {r.path for r in records}
        nodes: list[dict[str, Any]] = []
        edges: list[dict[str, Any]] = []
        degree: dict[str, int] = {}
        ghosts: dict[str, str] = {}

        for rec in records:
            folder = rec.path.rsplit("/", 1)[0] if "/" in rec.path else ""
            nodes.append(
                {
                    "id": rec.path,
                    "title": rec.title,
                    "folder": folder,
                    "tags": sorted(rec.parsed.tags),
                    "public": rec.visibility.public,
                }
            )
            targets: set[str] = set()
            for link in rec.parsed.links:
                resolved = self.resolve_link(link.target)
                if resolved is None:
                    if not public_only:
                        ghost_id = f"ghost:{link.target.lower()}"
                        ghosts[ghost_id] = link.target
                        targets.add(ghost_id)
                elif resolved != rec.path and resolved in visible:
                    targets.add(resolved)
            for target in sorted(targets):
                edges.append({"source": rec.path, "target": target})
                degree[rec.path] = degree.get(rec.path, 0) + 1
                degree[target] = degree.get(target, 0) + 1

        for ghost_id, title in sorted(ghosts.items()):
            nodes.append(
                {"id": ghost_id, "title": title, "folder": "", "tags": [], "public": False, "ghost": True}
            )
        for node in nodes:
            node["degree"] = degree.get(node["id"], 0)
        return {"nodes": nodes, "edges": edges}

    # ---- search ------------------------------------------------------------------
    def search(
        self,
        query: str,
        *,
        public_only: bool,
        limit: int = 20,
        tag: str | None = None,
        folder: str | None = None,
    ) -> list[dict[str, Any]]:
        needle = unicodedata.normalize("NFC", query.strip()).lower()
        if not needle:
            return []
        folder_prefix = folder.strip("/") + "/" if folder else None
        hits: list[tuple[int, NoteRecord]] = []
        for rec in self.records(public_only=public_only):
            if folder_prefix and not rec.path.startswith(folder_prefix):
                continue
            if tag and tag.lstrip("#").lower() not in {t.lower() for t in rec.parsed.tags}:
                continue
            score = self._score(rec, needle)
            if score:
                hits.append((score, rec))
        hits.sort(key=lambda item: (-item[0], item[1].path))
        return [
            {
                "path": rec.path,
                "title": rec.title,
                "score": score,
                "snippet": _snippet(rec.parsed.body, needle),
                "public": rec.visibility.public,
            }
            for score, rec in hits[:limit]
        ]

    @staticmethod
    def _score(rec: NoteRecord, needle: str) -> int:
        score = 0
        if needle in rec.title.lower():
            score += 10
        if needle in rec.path.lower():
            score += 5
        if any(needle in t.lower() for t in rec.parsed.tags):
            score += 3
        if needle in rec.parsed.body.lower():
            score += 1
        return score
