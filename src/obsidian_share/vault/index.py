"""In-memory index of a vault: link resolution, backlinks, graph and search.

Concurrency model (review finding: stale visibility under threads):

* ``IndexSnapshot`` is immutable. All read logic and every memoized derived value live on a
  snapshot, so a result can only ever be computed from, and cached with, the data it was
  derived from.
* ``VaultIndex`` owns the *current* snapshot reference. A write builds a brand-new snapshot
  and swaps one reference (atomic in CPython). Request handlers call ``snapshot()`` once and
  read only from it, so a write that lands mid-request cannot mix old and new data.

The index always holds *every* note. Anonymous web queries pass ``public_only=True`` so the
same structure serves both the public site and the authenticated MCP surface.
"""

from __future__ import annotations

import hashlib
import itertools
import logging
import threading
import unicodedata
from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any

from obsidian_share.vault.links import Target, candidates
from obsidian_share.vault.parser import ParsedNote, WikiLink, parse_note
from obsidian_share.vault.paths import PathError, ensure_note_path
from obsidian_share.vault.snippet import make_snippet
from obsidian_share.vault.visibility import PublishRules, Visibility, evaluate, glob_match
from obsidian_share.vault.walk import SafeRead, iter_vault_files, read_regular_file

MAX_NOTE_BYTES = 2_000_000
log = logging.getLogger(__name__)
_VERSIONS = itertools.count(1)


@dataclass(frozen=True)
class NoteRecord:
    path: str
    title: str
    text: str
    parsed: ParsedNote
    visibility: Visibility
    sha: str  # sha256 of the raw bytes on disk (what optimistic-concurrency writes compare)
    mtime: float
    size: int
    # Set when the note cannot be rewritten losslessly (too large / not valid UTF-8).
    readonly_reason: str | None = None

    @property
    def stem(self) -> str:
        return PurePosixPath(self.path).stem


@dataclass(frozen=True)
class _Tables:
    by_path: dict[str, str]
    by_stem: dict[str, tuple[str, ...]]
    by_alias: dict[str, tuple[str, ...]]


def _depth_key(path: str) -> tuple[int, str]:
    return (path.count("/"), path)


def visibility_of(
    rel: str, parsed: ParsedNote, rules: PublishRules, readonly_reason: str | None
) -> Visibility:
    """Fail closed: a note we could not read faithfully (oversize / not UTF-8) is never public,
    because its frontmatter (e.g. ``publish: false``) may be exactly what we failed to see."""
    if readonly_reason:
        return Visibility(False, f"unreadable: {readonly_reason}")
    return evaluate(rel, parsed, rules)


def make_record(rel: str, read: SafeRead, rules: PublishRules) -> NoteRecord:
    """Build a record from raw bytes; oversize and undecodable files are flagged read-only."""
    reason: str | None = None
    if read.oversize:
        text, reason = "", "oversize"
        sha = f"oversize:{read.size}:{int(read.mtime * 1000)}"
    else:
        sha = hashlib.sha256(read.data).hexdigest()
        try:
            text = read.data.decode("utf-8")
        except UnicodeDecodeError:
            text, reason = read.data.decode("utf-8", errors="replace"), "undecodable"
    # ``text`` keeps a leading BOM (it mirrors the file); ``parsed`` is built from BOM-less text.
    parsed = parse_note(text.removeprefix("\ufeff"))
    return NoteRecord(
        path=rel,
        title=parsed.title(PurePosixPath(rel).stem),
        text=text,
        parsed=parsed,
        visibility=visibility_of(rel, parsed, rules, reason),
        sha=sha,
        mtime=read.mtime,
        size=read.size,
        readonly_reason=reason,
    )


def _note_rel(raw: str) -> str | None:
    """Normalised note path, or None (logged) for anything that is not a safe .md path."""
    try:
        return ensure_note_path(raw)
    except PathError:
        log.debug("ignoring non-note or unsafe path %r", raw)
        return None


@dataclass(frozen=True, eq=False)
class IndexSnapshot:
    """Immutable view of the vault at one moment. Safe to share between threads."""

    rules: PublishRules
    notes: Mapping[str, NoteRecord]
    assets: frozenset[str]
    version: int
    _memo: dict[Hashable, Any] = field(default_factory=dict, init=False, repr=False)

    def _cached[T](self, key: Hashable, factory: Callable[[], T]) -> T:
        # Values are pure functions of this immutable snapshot, so a racing duplicate
        # computation is harmless and never stale.
        try:
            cached: T = self._memo[key]
            return cached
        except KeyError:
            value = self._memo[key] = factory()
            return value

    # ---- lookup ------------------------------------------------------------------
    def paths(self) -> list[str]:
        return sorted(self.notes)

    def get(self, rel: str) -> NoteRecord | None:
        return self.notes.get(rel)

    def records(self, *, public_only: bool = False) -> list[NoteRecord]:
        def build() -> tuple[NoteRecord, ...]:
            recs = (self.notes[p] for p in sorted(self.notes))
            return tuple(r for r in recs if r.visibility.public or not public_only)

        return list(self._cached(("records", public_only), build))

    def public_fingerprint(self) -> str:
        """Hash of everything anonymous visitors can see (public notes, the attachments they
        can embed, and the rules that shape rendering); unaffected by private-note edits."""

        def build() -> str:
            digest = hashlib.sha1(usedforsecurity=False)
            digest.update(repr(self.rules).encode())
            for rec in self.records(public_only=True):
                digest.update(f"{rec.path}\0{rec.sha}\0".encode())
            for asset in sorted(self.public_assets()):
                digest.update(f"asset:{asset}\0".encode())
            return digest.hexdigest()

        return str(self._cached("fingerprint", build))

    def _tables(self) -> _Tables:
        def build() -> _Tables:
            by_path = {p.lower(): p for p in self.notes}
            stems: dict[str, list[str]] = {}
            aliases: dict[str, list[str]] = {}
            for path, rec in self.notes.items():
                stems.setdefault(rec.stem.lower(), []).append(path)
                for alias in rec.parsed.aliases:
                    aliases.setdefault(alias.lower(), []).append(path)
            return _Tables(
                by_path=by_path,
                by_stem={k: tuple(sorted(v, key=_depth_key)) for k, v in stems.items()},
                by_alias={k: tuple(sorted(v, key=_depth_key)) for k, v in aliases.items()},
            )

        return self._cached("tables", build)

    def _is_public(self, path: str) -> bool:
        rec = self.notes.get(path)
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
        return self._resolve_in(self._tables(), target, public_only, self._is_public)

    def _resolve_in(self, tables: _Tables, target: str, public_only: bool, is_public: Callable[[str], bool]) -> str | None:
        wanted = unicodedata.normalize("NFC", target.strip()).lstrip("/").lower()
        stem = wanted.removesuffix(".md")
        exact = tables.by_path.get(stem + ".md")
        if exact and (not public_only or is_public(exact)):
            return exact
        for table in (tables.by_stem, tables.by_alias):
            found = table.get(stem)
            if found:
                picked = found[0]
                if public_only:
                    picked = next((c for c in found if is_public(c)), found[0])
                if not exact or is_public(picked):
                    return picked
        return exact

    def tables_after_rename(self, src: str, dst: str) -> _Tables:
        """The name tables as they will be once the note ``src`` has been renamed ``dst`` (``move_note`` uses them
        to see which wikilinks would start to mean another note)."""
        by_path: dict[str, str] = {}
        stems: dict[str, list[str]] = {}
        aliases: dict[str, list[str]] = {}
        for path, rec in self.notes.items():
            moved = dst if path == src else path
            by_path[moved.lower()] = moved
            stems.setdefault(PurePosixPath(moved).stem.lower(), []).append(moved)
            for alias in rec.parsed.aliases:
                aliases.setdefault(alias.lower(), []).append(moved)
        return _Tables(
            by_path=by_path,
            by_stem={k: tuple(sorted(v, key=_depth_key)) for k, v in stems.items()},
            by_alias={k: tuple(sorted(v, key=_depth_key)) for k, v in aliases.items()},
        )

    def resolve_link_after_rename(self, tables: _Tables, target: str, src: str, dst: str) -> str | None:
        """``resolve_link`` against the tables of ``tables_after_rename``; the renamed note keeps its visibility."""
        return self._resolve_in(tables, target, False, lambda path: self._is_public(src if path == dst else path))

    def resolve_relative(self, source: str, path: str, *, public_only: bool = False) -> str | None:
        """Resolve a standard ``[text](path.md)`` link written in ``source`` (see vault/links.py)."""
        by_path = self._tables().by_path
        for candidate in candidates(source, Target(path)):
            found = by_path.get(candidate.lower())
            if found and (not public_only or self._is_public(found)):
                return found
        return None

    def _asset_paths(self) -> dict[str, str]:
        return self._cached("asset-paths", lambda: {a.lower(): a for a in self.assets})

    def resolve_relative_asset(self, source: str, path: str) -> str | None:
        by_lower = self._asset_paths()
        for candidate in candidates(source, Target(path)):
            found = by_lower.get(candidate.lower())
            if found:
                return found
        return None

    def canonical_note(self, path: str) -> str | None:
        """The stored spelling of an existing note path (case-insensitive), else None."""
        return self._tables().by_path.get(unicodedata.normalize("NFC", path).lower())

    def canonical_asset(self, path: str) -> str | None:
        return self._asset_paths().get(unicodedata.normalize("NFC", path).lower())

    def _embeds_an_asset(self, source: str, link: WikiLink) -> bool:
        """An embed that points at an existing attachment is not a (broken) note link."""
        if not link.embed:
            return False
        found = self.resolve_relative_asset(source, link.target) if link.relative else self.resolve_asset(link.target)
        return found is not None

    def unresolved(self, path: str) -> list[str]:
        """Targets of links in ``path`` that lead nowhere: neither a note nor (for embeds) an attachment."""
        rec = self.notes.get(path)
        if rec is None:
            return []
        return sorted(
            {
                link.target
                for link in rec.parsed.links
                if self.resolve_from(path, link) is None and not self._embeds_an_asset(path, link)
            }
        )

    def resolve_from(self, source: str, link: WikiLink, *, public_only: bool = False) -> str | None:
        """Resolve a link found in the note ``source``: by name for [[wikilinks]], by path for [](links)."""
        if link.relative:
            return self.resolve_relative(source, link.target, public_only=public_only)
        return self.resolve_link(link.target, public_only=public_only)

    def _link_maps(
        self, public_only: bool
    ) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
        def build() -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
            out: dict[str, tuple[str, ...]] = {}
            back: dict[str, list[str]] = {}
            for path in sorted(self.notes):
                seen: dict[str, None] = {}
                for link in self.notes[path].parsed.links:
                    resolved = self.resolve_from(path, link, public_only=public_only)
                    if resolved and resolved != path:
                        seen.setdefault(resolved)
                out[path] = tuple(seen)
                for target in seen:
                    back.setdefault(target, []).append(path)
            return out, {k: tuple(v) for k, v in back.items()}

        return self._cached(("links", public_only), build)

    def outlinks(self, path: str) -> list[str]:
        return list(self._link_maps(False)[0].get(path, ()))

    def backlinks(self, path: str, *, public_only: bool = False) -> list[str]:
        sources = self._link_maps(public_only)[1].get(path, ())
        return [s for s in sources if not public_only or self._is_public(s)]

    # ---- assets ------------------------------------------------------------------
    def resolve_asset(self, name: str) -> str | None:
        """Find an attachment by vault path or bare file name (shortest path wins)."""
        wanted = unicodedata.normalize("NFC", name.strip()).lstrip("/")
        if wanted in self.assets:
            return wanted

        def build() -> dict[str, str]:
            by_name: dict[str, str] = {}
            for asset in sorted(self.assets, key=_depth_key, reverse=True):
                by_name[asset.rsplit("/", 1)[-1].lower()] = asset
            return by_name

        return self._cached("asset-names", build).get(wanted.lower())

    def _servable(self, asset: str) -> bool:
        """May the website serve this attachment, were a public note to embed it? (inside the published
        folder, not excluded)"""
        return asset.startswith(self.rules.scope) and not any(glob_match(p, asset) for p in self.rules.exclude_globs)

    def resolve_servable_asset(self, name: str) -> str | None:
        """``resolve_asset`` that prefers an attachment the site may serve: with ``raw/pic.png`` and
        ``wiki/sub/pic.png``, the bare name ``pic.png`` on a public page means the second, not the shorter
        private one."""
        found = self.resolve_asset(name)
        if found is not None and self._servable(found):
            return found
        wanted = unicodedata.normalize("NFC", name.strip()).lstrip("/")
        if "/" in wanted:
            return None
        return self._servable_by_name().get(wanted.lower())

    def _servable_by_name(self) -> dict[str, str]:
        """file name (lower case) -> the shallowest attachment the site may serve; built once per snapshot, so a
        bare embed that matches nothing (every ``![[Some Note]]``) costs a dictionary lookup, not a scan."""

        def build() -> dict[str, str]:
            table: dict[str, str] = {}
            for asset in sorted((a for a in self.assets if self._servable(a)), key=_depth_key, reverse=True):
                table[asset.rsplit("/", 1)[-1].lower()] = asset  # shallower paths overwrite deeper ones
            return table

        return self._cached("servable-asset-names", build)

    def resolve_public_asset(self, name: str) -> str | None:
        """The attachment a public page showing ``name`` really serves, or None (looks like a missing file)."""
        found = self.resolve_servable_asset(name)
        return found if found is not None and found in self.public_assets() else None

    def public_assets(self) -> frozenset[str]:
        """Attachments embedded by a public note and servable (inside the published folder, not excluded)."""

        def build() -> frozenset[str]:
            found: set[str] = set()
            for rec in self.records(public_only=True):
                for link in rec.parsed.links:
                    asset = None
                    if link.embed:
                        asset = (
                            self.resolve_relative_asset(rec.path, link.target) if link.relative else self.resolve_servable_asset(link.target)
                        )
                    if asset and self._servable(asset):
                        found.add(asset)
            return frozenset(found)

        return self._cached("public-assets", build)

    # ---- graph -------------------------------------------------------------------
    def graph(self, *, public_only: bool) -> dict[str, list[dict[str, Any]]]:
        """Cached per snapshot; callers must treat the result as read-only."""
        return self._cached(("graph", public_only), lambda: self._build_graph(public_only))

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
                resolved = self.resolve_from(rec.path, link, public_only=public_only)
                if resolved is None:
                    if self._embeds_an_asset(rec.path, link):
                        continue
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
        return self.search_with_total(query, public_only=public_only, limit=limit, tag=tag, folder=folder)[0]

    def search_with_total(
        self,
        query: str,
        *,
        public_only: bool,
        limit: int = 20,
        tag: str | None = None,
        folder: str | None = None,
        visibility: str = "all",
    ) -> tuple[list[dict[str, Any]], int]:
        """(the best ``limit`` hits with snippets, the number of ALL matches). Snippets are built only
        for the returned page, so a large ``limit`` is the caller's explicit choice."""
        needle = unicodedata.normalize("NFC", query.strip()).lower()
        if not needle:
            return [], 0
        folder_prefix = folder.strip("/") + "/" if folder else None
        wanted_tag = tag.lstrip("#").lower() if tag else None
        hits: list[tuple[int, NoteRecord]] = []
        # a PUBLIC search must not match, or quote, what the page renders away (link destinations):
        # that is how the path of a private note would leak
        bodies = self._public_bodies() if public_only else None
        for rec in self.records(public_only=public_only):
            if folder_prefix and not rec.path.startswith(folder_prefix):
                continue
            if visibility != "all" and rec.visibility.public != (visibility == "public"):
                continue
            if wanted_tag and wanted_tag not in {t.lower() for t in rec.parsed.tags}:
                continue
            score = self._score(rec, needle, bodies[rec.path] if bodies else None)
            if score:
                hits.append((score, rec))
        hits.sort(key=lambda item: (-item[0], item[1].path))
        return [
            {
                "path": rec.path,
                "title": rec.title,
                "score": score,
                "snippet": make_snippet(bodies[rec.path] if bodies else rec.parsed.body, needle),
                "public": rec.visibility.public,
            }
            for score, rec in hits[:limit]
        ], len(hits)

    def _public_bodies(self) -> dict[str, str]:
        return self._cached("public-bodies", lambda: {r.path: r.parsed.public_text for r in self.records(public_only=True)})

    @staticmethod
    def _score(rec: NoteRecord, needle: str, body: str | None = None) -> int:
        score = 0
        if needle in rec.title.lower():
            score += 10
        if needle in rec.path.lower():
            score += 5
        if any(needle in t.lower() for t in rec.parsed.tags):
            score += 3
        if needle in (rec.parsed.body if body is None else body).lower():
            score += 1
        return score


class VaultIndex:
    """Holder of the current snapshot. Writers serialize on a lock and swap the reference.

    Read helpers below delegate to ``snapshot()`` for convenience; code that needs several
    consistent reads (a web request, an MCP call) must take ``snapshot()`` once instead.
    """

    def __init__(self, root: Path, rules: PublishRules) -> None:
        self.root = root
        self._write_lock: threading.RLock = threading.RLock()
        self._snapshot = IndexSnapshot(
            rules=rules,
            notes=MappingProxyType({}),
            assets=frozenset(),
            version=next(_VERSIONS),
        )

    # ---- snapshots ---------------------------------------------------------------
    def snapshot(self) -> IndexSnapshot:
        return self._snapshot

    @property
    def version(self) -> int:
        return self._snapshot.version

    @property
    def rules(self) -> PublishRules:
        return self._snapshot.rules

    def _publish(
        self,
        *,
        notes: Mapping[str, NoteRecord] | None = None,
        assets: frozenset[str] | None = None,
        rules: PublishRules | None = None,
    ) -> None:
        current = self._snapshot
        self._snapshot = IndexSnapshot(
            rules=rules if rules is not None else current.rules,
            notes=MappingProxyType(dict(notes)) if notes is not None else current.notes,
            assets=assets if assets is not None else current.assets,
            version=next(_VERSIONS),
        )

    # ---- construction / mutation -------------------------------------------------
    @classmethod
    def build(cls, root: Path, rules: PublishRules) -> VaultIndex:
        index = cls(root, rules)
        index.rebuild()
        return index

    @property
    def write_lock(self) -> threading.RLock:
        """Hold this around read-check-write sequences (e.g. an MCP write's sha check, disk
        write and index update) so no other writer can interleave."""
        return self._write_lock

    def _scan(self, rules: PublishRules) -> tuple[dict[str, NoteRecord], frozenset[str]]:
        notes: dict[str, NoteRecord] = {}
        assets: set[str] = set()
        for _file, rel in iter_vault_files(self.root):
            if not rel.lower().endswith(".md"):
                assets.add(rel)
                continue
            try:
                read = read_regular_file(self.root, rel, max_bytes=MAX_NOTE_BYTES)
            except PermissionError:
                log.warning("skipping unreadable note %s (permission denied)", rel)
                continue
            if read is not None:
                notes[rel] = make_record(rel, read, rules)
        return notes, frozenset(assets)

    def rebuild(self) -> None:
        """Re-scan the whole vault and publish ONE snapshot (used at start and after a pull)."""
        with self._write_lock:
            notes, assets = self._scan(self._snapshot.rules)
            self._publish(notes=notes, assets=assets)

    def apply(
        self,
        changed: Iterable[str] = (),
        removed: Iterable[str] = (),
        *,
        rules: PublishRules | None = None,
        rescan_assets: bool = False,
    ) -> None:
        """Apply a batch (what a git pull or an MCP write produces) as ONE new snapshot.

        Non-note and unsafe paths are skipped, so a raw ``git diff --name-only`` list can be
        passed straight in. A transient I/O error keeps that note's previous record instead of
        silently dropping it from the index.
        """
        with self._write_lock:
            current = self._snapshot
            active = rules if rules is not None else current.rules
            notes = dict(current.notes)
            if rules is not None:
                notes = {
                    path: replace(
                        rec, visibility=visibility_of(path, rec.parsed, rules, rec.readonly_reason)
                    )
                    for path, rec in notes.items()
                }
            for raw in removed:
                if (rel := _note_rel(raw)) is not None:
                    notes.pop(rel, None)
            for raw in changed:
                if (rel := _note_rel(raw)) is None:
                    continue
                try:
                    read = read_regular_file(self.root, rel, max_bytes=MAX_NOTE_BYTES)
                except OSError as exc:
                    log.warning("keeping previous record of %s: %s", rel, exc)
                    continue
                if read is None:
                    notes.pop(rel, None)
                else:
                    notes[rel] = make_record(rel, read, active)
            assets = self._scan_assets() if rescan_assets else None
            self._publish(notes=notes, assets=assets, rules=rules)

    def _scan_assets(self) -> frozenset[str]:
        return frozenset(
            rel for _file, rel in iter_vault_files(self.root) if not rel.lower().endswith(".md")
        )

    def update_files(self, rels: Iterable[str]) -> None:
        """Strict variant of ``apply``: unsafe or non-note paths raise PathError."""
        self.apply(changed=[ensure_note_path(rel) for rel in rels])

    def update_file(self, rel: str) -> None:
        self.update_files([rel])

    def remove_file(self, rel: str) -> None:
        self.apply(removed=[rel])

    def set_rules(self, rules: PublishRules) -> None:
        self.apply(rules=rules)

    # ---- convenience reads (each call uses the then-current snapshot) -------------
    def paths(self) -> list[str]:
        return self._snapshot.paths()

    def get(self, rel: str) -> NoteRecord | None:
        return self._snapshot.get(rel)

    def records(self, *, public_only: bool = False) -> list[NoteRecord]:
        return self._snapshot.records(public_only=public_only)

    def public_fingerprint(self) -> str:
        return self._snapshot.public_fingerprint()

    def resolve_link(self, target: str, *, public_only: bool = False) -> str | None:
        return self._snapshot.resolve_link(target, public_only=public_only)

    def resolve_from(self, source: str, link: WikiLink, *, public_only: bool = False) -> str | None:
        return self._snapshot.resolve_from(source, link, public_only=public_only)

    def resolve_relative(self, source: str, path: str, *, public_only: bool = False) -> str | None:
        return self._snapshot.resolve_relative(source, path, public_only=public_only)

    def resolve_relative_asset(self, source: str, path: str) -> str | None:
        return self._snapshot.resolve_relative_asset(source, path)

    def unresolved(self, path: str) -> list[str]:
        return self._snapshot.unresolved(path)

    def resolve_asset(self, name: str) -> str | None:
        return self._snapshot.resolve_asset(name)

    def public_assets(self) -> frozenset[str]:
        return self._snapshot.public_assets()

    def resolve_public_asset(self, name: str) -> str | None:
        return self._snapshot.resolve_public_asset(name)

    def outlinks(self, path: str) -> list[str]:
        return self._snapshot.outlinks(path)

    def backlinks(self, path: str, *, public_only: bool = False) -> list[str]:
        return self._snapshot.backlinks(path, public_only=public_only)

    def graph(self, *, public_only: bool) -> dict[str, list[dict[str, Any]]]:
        return self._snapshot.graph(public_only=public_only)

    def local_graph(
        self, center: str, *, depth: int, public_only: bool
    ) -> dict[str, list[dict[str, Any]]]:
        return self._snapshot.local_graph(center, depth=depth, public_only=public_only)

    def search(
        self,
        query: str,
        *,
        public_only: bool,
        limit: int = 20,
        tag: str | None = None,
        folder: str | None = None,
    ) -> list[dict[str, Any]]:
        return self._snapshot.search(
            query, public_only=public_only, limit=limit, tag=tag, folder=folder
        )
