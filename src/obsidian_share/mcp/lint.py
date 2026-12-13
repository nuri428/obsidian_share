"""Wiki lint: the problems an agent maintaining a wiki should be told about.

Pure function over one immutable index snapshot, so it is cheap to test and cannot change anything. It runs
over the FULL vault (like every MCP read): ``hidden_by_rules`` and ``public_links_to_private`` exist
precisely because the website shows less than the agent sees.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from typing import Any

from obsidian_share.vault.index import IndexSnapshot, NoteRecord
from obsidian_share.vault.parser import scalar_text


def _has_sources(value: Any) -> bool:
    if isinstance(value, (list, tuple)):
        return any(scalar_text(item) for item in value)
    return scalar_text(value) is not None


def lint_vault(
    snap: IndexSnapshot,
    *,
    scope: str,
    special: Collection[str],
    requires_sources: bool,
    scope_is_public: bool,
    limit: int,
) -> dict[str, Any]:
    """``scope``: vault-path prefix of the pages to check ("" = all). ``special``: index/log pages.
    ``scope_is_public``: the scope is the published folder, so a page hidden inside it is worth reporting."""
    notes: list[NoteRecord] = sorted((r for r in snap.records() if r.path.startswith(scope)), key=lambda r: r.path)
    regular = [r for r in notes if r.path not in special]
    found: dict[str, list[Any]] = {}

    # "nobody links here" as a VISITOR sees it when the scope is the published folder: a link from a private
    # note does not make a public page reachable on the website
    found["orphans"] = [
        r.path for r in regular
        if (r.visibility.public or not scope_is_public)  # a hidden page is not on the site: hidden_by_rules covers it
        and not snap.backlinks(r.path, public_only=scope_is_public)
    ]
    found["broken_links"] = sorted(
        ({"path": r.path, "target": target} for r in notes for target in snap.unresolved(r.path)),
        key=lambda item: (item["path"], item["target"]),
    )
    if requires_sources:
        found["missing_sources"] = [r.path for r in regular if not _has_sources(r.parsed.frontmatter.get("sources"))]
    if scope_is_public:
        found["hidden_by_rules"] = [{"path": r.path, "reason": r.visibility.reason} for r in notes if not r.visibility.public]
    leaks: list[dict[str, str]] = []
    for record in notes:
        if not record.visibility.public:
            continue
        seen: set[str] = set()
        for link in record.parsed.links:
            target = snap.resolve_from(record.path, link)
            if target is None or target in seen:
                continue
            shown = snap.resolve_from(record.path, link, public_only=True)
            shown_record = snap.get(shown) if shown is not None else None
            if shown_record is not None and shown_record.visibility.public:
                continue  # the website resolves it to a PUBLIC page (a public namesake wins): nothing dead
            linked = snap.get(target)
            if linked is not None and not linked.visibility.public:
                seen.add(target)
                leaks.append({"path": record.path, "target": target})
    found["public_links_to_private"] = sorted(leaks, key=lambda item: (item["path"], item["target"]))
    # an image a public page embeds that the website will not serve (outside the published folder, excluded):
    # the page shows only its alt text
    unserved: list[dict[str, str]] = []
    for record in notes:
        if not record.visibility.public:
            continue
        reported: set[str] = set()
        for link in record.parsed.links:
            if not link.embed:
                continue
            if link.relative:
                asset = snap.resolve_relative_asset(record.path, link.target)
                served = asset in snap.public_assets()
            else:
                asset = snap.resolve_asset(link.target)
                served = snap.resolve_public_asset(link.target) is not None
            if asset and not served and asset not in reported:
                reported.add(asset)
                unserved.append({"path": record.path, "target": asset})
    found["unserved_assets"] = sorted(unserved, key=lambda item: (item["path"], item["target"]))
    by_title: dict[str, list[str]] = defaultdict(list)
    for record in regular:
        by_title[record.title].append(record.path)
    found["duplicate_titles"] = [{"title": title, "paths": sorted(paths)} for title, paths in sorted(by_title.items()) if len(paths) > 1]

    counts = {name: len(items) for name, items in found.items()}
    report: dict[str, Any] = {"scope": scope, "checks": list(found), "counts": counts}
    report.update({name: items[:limit] for name, items in found.items()})
    report["truncated"] = any(count > limit for count in counts.values())
    return report
