"""In-memory index of a vault: link resolution, backlinks, graph and search.

The index always holds *every* note. Anonymous web queries pass ``public_only=True`` so the
same structure serves both the public site and the authenticated MCP surface.

Derived data (lookup tables, link maps, graph, public assets, fingerprint) is memoized per
``version``. The version comes from a process-wide counter, so two index instances can never
share a version and a rebuilt index can never be mistaken for the old one by a cache.
Mutations are expected to be serialized by the caller (the git/sync lock).
"""

from __future__ import annotations

import hashlib
import itertools
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any

from obsidian_share.vault.parser import ParsedNote, parse_note
from obsidian_share.vault.paths import PathError, ensure_note_path, normalize_rel
from obsidian_share.vault.snippet import make_snippet
from obsidian_share.vault.visibility import PublishRules, Visibility, evaluate, glob_match
from obsidian_share.vault.walk import is_safe_file, iter_vault_files

MAX_NOTE_BYTES = 2_000_000
_VERSIONS = itertools.count(1)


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


@dataclass(frozen=True)
class _Tables:
    by_path: dict[str, str]
    by_stem: dict[str, tuple[str, ...]]
    by_alias: dict[str, tuple[str, ...]]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _depth_key(path: str) -> tuple[int, str]:
    return (path.count("/"), path)


class VaultIndex:
    def __init__(self, root: Path, rules: PublishRules) -> None:
        self.root = root
        self.rules = rules
        self.version = next(_VERSIONS)
        self._records: dict[str, NoteRecord] = {}
        self._assets: set[str] = set()
        self._memo: dict[Any, Any] = {}
        self._memo_version = -1

    # ---- construction / mutation -------------------------------------------------
    @classmethod
    def build(cls, root: Path, rules: PublishRules) -> VaultIndex:
        index = cls(root, rules)
        for file, rel in iter_vault_files(root):
            if rel.lower().endswith(".md"):
                index._load(file, rel)
            else:
                index._assets.add(rel)
        index._touch()
        return index

    def _touch(self) -> None:
        self.version = next(_VERSIONS)

    def _load(self, file: Path, rel: str) -> None:
        stat = file.stat()
        text = (
            ""
            if stat.st_size > MAX_NOTE_BYTES
            else file.read_text(encoding="utf-8", errors="replace")
        )
        parsed = parse_note(text)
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
        rel = ensure_note_path(rel)
        file = self._disk_path(rel)
        if file is None:
            self._records.pop(rel, None)
        else:
            self._load(file, rel)
        self._touch()

    def remove_file(self, rel: str) -> None:
        try:
            rel = normalize_rel(rel)
        except PathError:
            return
        self._records.pop(rel, None)
        self._touch()

    def set_rules(self, rules: PublishRules) -> None:
        self._records = {
            path: replace(rec, visibility=evaluate(path, rec.parsed, rules))
            for path, rec in self._records.items()
        }
        self.rules = rules
        self._touch()

    def refresh_assets(self) -> None:
        """Re-scan non-note files (cheap; called after pulls or attachment writes)."""
        self._assets = {rel for _, rel in iter_vault_files(self.root) if not rel.lower().endswith(".md")}
        self._touch()

    def _disk_path(self, rel: str) -> Path | None:
        for candidate in (self.root / rel, self.root / unicodedata.normalize("NFD", rel)):
            if is_safe_file(self.root, candidate):
                return candidate
        return None

    def _cached(self, key: Any, factory: Callable[[], Any]) -> Any:
        if self._memo_version != self.version:
            self._memo = {}
            self._memo_version = self.version
        if key not in self._memo:
            self._memo[key] = factory()
        return self._memo[key]

    # ---- lookup ------------------------------------------------------------------
    def paths(self) -> list[str]:
        return sorted(self._records)

    def get(self, rel: str) -> NoteRecord | None:
        return self._records.get(rel)

    def records(self, *, public_only: bool = False) -> list[NoteRecord]:
        def build() -> tuple[NoteRecord, ...]:
            recs = (self._records[p] for p in sorted(self._records))
            return tuple(r for r in recs if r.visibility.public or not public_only)

        return list(self._cached(("records", public_only), build))

    def public_fingerprint(self) -> str:
        """Hash of everything anonymous visitors can see; unaffected by private-note edits."""

        def build() -> str:
            digest = hashlib.sha1(usedforsecurity=False)
            for rec in self.records(public_only=True):
                digest.update(f"{rec.path}\0{rec.sha}\0".encode())
            return digest.hexdigest()

        return str(self._cached("fingerprint", build))

    def _tables(self) -> _Tables:
        def build() -> _Tables:
            by_path = {p.lower(): p for p in self._records}
            stems: dict[str, list[str]] = {}
            aliases: dict[str, list[str]] = {}
            for path, rec in self._records.items():
                stems.setdefault(rec.stem.lower(), []).append(path)
                for alias in rec.parsed.aliases:
                    aliases.setdefault(alias.lower(), []).append(path)
            return _Tables(
                by_path=by_path,
                by_stem={k: tuple(sorted(v, key=_depth_key)) for k, v in stems.items()},
                by_alias={k: tuple(sorted(v, key=_depth_key)) for k, v in aliases.items()},
            )

        return self._cached("tables", build)  # type: ignore[no-any-return]

    def _is_public(self, path: str) -> bool:
        rec = self._records.get(path)
        return bool(rec and rec.visibility.public)

    def _pick(self, candidates: Sequence[str], public_only: bool) -> str:
        if public_only:
            for candidate in candidates:
                if self._is_public(candidate):
                    return candidate
        return candidates[0]

    def resolve_link(self, target: str, *, public_only: bool = False) -> str | None:
        """Resolve a wikilink target the way Obsidian does: path, then name, then alias.

        With ``public_only`` a public note wins over a same-named private one, so a private
        note can never shadow (and silently break) links to a public note.
        """
        tables = self._tables()
        wanted = unicodedata.normalize("NFC", target.strip()).lstrip("/").lower()
        stem = wanted.removesuffix(".md")
        exact = tables.by_path.get(stem + ".md")
        if exact and (not public_only or self._is_public(exact)):
            return exact
        for table in (tables.by_stem, tables.by_alias):
            found = table.get(stem)
            if found:
                picked = self._pick(found, public_only)
                if not exact or self._is_public(picked):
                    return picked
        return exact

    def _link_maps(
        self, public_only: bool
    ) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
        def build() -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
            out: dict[str, tuple[str, ...]] = {}
            back: dict[str, list[str]] = {}
            for path in sorted(self._records):
                seen: dict[str, None] = {}
                for link in self._records[path].parsed.links:
                    resolved = self.resolve_link(link.target, public_only=public_only)
                    if resolved and resolved != path:
                        seen.setdefault(resolved)
                out[path] = tuple(seen)
                for target in seen:
                    back.setdefault(target, []).append(path)
            return out, {k: tuple(v) for k, v in back.items()}

        return self._cached(("links", public_only), build)  # type: ignore[no-any-return]

    def outlinks(self, path: str) -> list[str]:
        return list(self._link_maps(False)[0].get(path, ()))

    def backlinks(self, path: str, *, public_only: bool = False) -> list[str]:
        sources = self._link_maps(public_only)[1].get(path, ())
        return [s for s in sources if not public_only or self._is_public(s)]

    # ---- assets ------------------------------------------------------------------
    def resolve_asset(self, name: str) -> str | None:
        """Find an attachment by vault path or bare file name (shortest path wins)."""
        wanted = unicodedata.normalize("NFC", name.strip()).lstrip("/")
        if wanted in self._assets:
            return wanted

        def build() -> dict[str, str]:
            by_name: dict[str, str] = {}
            for asset in sorted(self._assets, key=_depth_key, reverse=True):
                by_name[asset.rsplit("/", 1)[-1].lower()] = asset
            return by_name

        return self._cached("asset-names", build).get(wanted.lower())  # type: ignore[no-any-return]

    def public_assets(self) -> frozenset[str]:
        """Attachments embedded by a public note and not excluded by the publish rules."""

        def build() -> frozenset[str]:
            found: set[str] = set()
            for rec in self.records(public_only=True):
                for link in rec.parsed.links:
                    asset = self.resolve_asset(link.target) if link.embed else None
                    if asset and not any(glob_match(p, asset) for p in self.rules.exclude_globs):
                        found.add(asset)
            return frozenset(found)

        return self._cached("public-assets", build)  # type: ignore[no-any-return]

    # ---- graph -------------------------------------------------------------------
    def graph(self, *, public_only: bool) -> dict[str, list[dict[str, Any]]]:
        """Cached per version; callers must treat the result as read-only."""
        return self._cached(("graph", public_only), lambda: self._build_graph(public_only))  # type: ignore[no-any-return]

    def _build_graph(self, public_only: bool) -> dict[str, list[dict[str, Any]]]:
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
                resolved = self.resolve_link(link.target, public_only=public_only)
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

    def local_graph(
        self, center: str, *, depth: int, public_only: bool
    ) -> dict[str, list[dict[str, Any]]]:
        full = self.graph(public_only=public_only)
        known = {n["id"] for n in full["nodes"]}
        if center not in known:
            return {"nodes": [], "edges": []}
        neighbours: dict[str, set[str]] = {}
        for edge in full["edges"]:
            neighbours.setdefault(edge["source"], set()).add(edge["target"])
            neighbours.setdefault(edge["target"], set()).add(edge["source"])
        reached, frontier = {center}, {center}
        for _ in range(max(depth, 0)):
            frontier = {n for f in frontier for n in neighbours.get(f, ())} - reached
            reached |= frontier
        return {
            "nodes": [n for n in full["nodes"] if n["id"] in reached],
            "edges": [e for e in full["edges"] if e["source"] in reached and e["target"] in reached],
        }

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
        wanted_tag = tag.lstrip("#").lower() if tag else None
        hits: list[tuple[int, NoteRecord]] = []
        for rec in self.records(public_only=public_only):
            if folder_prefix and not rec.path.startswith(folder_prefix):
                continue
            if wanted_tag and wanted_tag not in {t.lower() for t in rec.parsed.tags}:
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
                "snippet": make_snippet(rec.parsed.body, needle),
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
