"""Vault kinds. A profile supplies DEFAULTS and a starter template; it never changes the rules of the game.

``obsidian``   a vault edited in the Obsidian app: opt-in publishing, nothing scaffolded.
``llm_wiki``   a wiki an LLM agent writes and maintains while humans read the website: private by default,
               only the wiki folder is published, a configurable private tag keeps a page inside it private.

What a profile can NOT do: the publish-rule engine ("private wins"), the ``confirm_public`` write guard, the
operator limits on widening publication, and every other security check live in the core and are not
parameterised by kind.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass

from obsidian_share.vault.paths import is_blocked_segment
from obsidian_share.vault.visibility import PublishRules

RESERVED_TOP_LEVEL = frozenset({"raw"})  # the scaffold's private source folder
DEFAULT_WIKI_DIR = "wiki"
DEFAULT_PRIVATE_TAGS = ("private",)
MAX_WIKI_DIR = 100
_FORBIDDEN = frozenset("*?[]{}\\\"'<>|:#%")


class ProfileError(ValueError):
    """An invalid kind or profile option (the message is safe to show to an administrator)."""


def validate_wiki_dir(raw: str) -> str:
    """A vault-relative folder name, safe to put into a glob (``<dir>/**``) and a path."""
    text = unicodedata.normalize("NFC", raw).strip().rstrip("/")
    if not text or len(text) > MAX_WIKI_DIR:
        raise ProfileError(f"위키 폴더는 1~{MAX_WIKI_DIR}자의 볼트 안 상대 경로여야 합니다")
    if text.startswith("/") or any(ord(c) < 32 or c == "\x7f" or c in _FORBIDDEN for c in text):
        raise ProfileError("위키 폴더에 쓸 수 없는 문자가 있습니다 (절대 경로, 제어 문자, * ? [ ] \\ 등)")
    parts = text.split("/")
    if any(part in ("", ".", "..") or part.startswith(".") or is_blocked_segment(part) for part in parts):
        raise ProfileError("위키 폴더에 '..', 숨김 폴더(.으로 시작), .git/.obsidian은 쓸 수 없습니다")
    if parts[0].lower() in RESERVED_TOP_LEVEL or text.lower() == "schema.md":
        raise ProfileError("위키 폴더는 'raw'(원본 자료, 비공개)나 SCHEMA.md와 같은 이름일 수 없습니다")
    return "/".join(parts)


@dataclass(frozen=True)
class VaultProfile:
    kind: str
    label: str
    description: str
    requires_sources: bool = False  # lint flags pages without a `sources` frontmatter entry

    def folder_scope(self, wiki_dir: str = DEFAULT_WIKI_DIR) -> str:
        """The vault-path prefix this kind publishes and lints ("" = the whole vault, no confinement)."""
        return ""

    def special_pages(self, wiki_dir: str = DEFAULT_WIKI_DIR) -> frozenset[str]:
        """Pages that are infrastructure (index, log): never reported as orphans or for missing sources."""
        return frozenset()

    def default_rules(self, *, wiki_dir: str = DEFAULT_WIKI_DIR, private_tags: tuple[str, ...] = DEFAULT_PRIVATE_TAGS) -> PublishRules:
        return PublishRules()

    def scaffold(self, *, wiki_dir: str = DEFAULT_WIKI_DIR, private_tags: tuple[str, ...] = DEFAULT_PRIVATE_TAGS) -> dict[str, str]:
        return {}

    def landing_path(self, *, wiki_dir: str = DEFAULT_WIKI_DIR) -> str | None:
        return None


class LlmWikiProfile(VaultProfile):
    def default_rules(self, *, wiki_dir: str = DEFAULT_WIKI_DIR, private_tags: tuple[str, ...] = DEFAULT_PRIVATE_TAGS) -> PublishRules:
        return PublishRules(
            default_policy="opt_in",
            include_globs=(f"{wiki_dir}/**",),
            public_tags=(),  # being inside the wiki folder is what publishes; a stray #public elsewhere must not
            private_tags=tuple(private_tags),
            scope=self.folder_scope(wiki_dir),  # nothing outside the folder is public, not even `publish: true`
        )

    def landing_path(self, *, wiki_dir: str = DEFAULT_WIKI_DIR) -> str | None:
        return f"{wiki_dir}/index.md"

    def folder_scope(self, wiki_dir: str = DEFAULT_WIKI_DIR) -> str:
        return f"{wiki_dir}/"

    def special_pages(self, wiki_dir: str = DEFAULT_WIKI_DIR) -> frozenset[str]:
        return frozenset({f"{wiki_dir}/index.md", f"{wiki_dir}/log.md"})

    def scaffold(self, *, wiki_dir: str = DEFAULT_WIKI_DIR, private_tags: tuple[str, ...] = DEFAULT_PRIVATE_TAGS) -> dict[str, str]:
        tags = ", ".join(f"`{tag}`" for tag in private_tags)
        first_tag = private_tags[0] if private_tags else "private"
        return {
            f"{wiki_dir}/index.md": """---
title: Index
---
# Index

A catalogue of every page in this wiki, one line each: a link and a one-sentence summary. It is updated
on every ingest, and it is the first thing a reader (or an agent answering a question) opens.

## Pages

_No pages yet._ What happened and when is recorded in the [log](log.md).
""",
            f"{wiki_dir}/log.md": """---
title: Log
---
# Log

Append-only and chronological, newest at the bottom. One entry per operation, in exactly this shape so it
can be searched and parsed:

`## [YYYY-MM-DD] ingest | Title of the source`

Back to the [index](index.md).
""",
            "SCHEMA.md": f"""---
title: Wiki schema
---
# Wiki schema: read this first

This vault is a wiki that an LLM agent writes and maintains. Humans read it on the website. The agent does
the bookkeeping: summarising, cross-linking, keeping the index and the log current, and flagging problems.

## Layout
- `raw/`: source material to ingest. Sources are immutable: never edit them, summarise them into the wiki.
  This folder is private.
- `{wiki_dir}/`: the wiki. **Everything in this folder is published on the website.**
- `{wiki_dir}/index.md`: a catalogue of every wiki page, one line each. Update it on every ingest.
- `{wiki_dir}/log.md`: append-only log. Entry format: `## [YYYY-MM-DD] ingest | Title`.
- `SCHEMA.md`: this file. Private. Improve it when you learn what works.

## Page conventions
- One topic per page; kebab-case file names (`attention-mechanism.md`); the title is the first `# heading`.
- Frontmatter: `title`, `sources` (the `raw/` files or URLs the page is based on), `updated` (YYYY-MM-DD),
  optional `tags`. A page without `sources` is a warning in `obsidian_lint`.
- Link pages with standard Markdown links relative to the page's folder: `[Attention](attention-mechanism.md)`.
  `[[Wikilinks]]` also work. Link generously: a page nobody links to is invisible (an "orphan").
- State uncertainty and contradictions explicitly; when a new source contradicts a page, update the page and
  say what changed and why.

## Privacy
- Writing under `{wiki_dir}/` PUBLISHES the page. Pass `confirm_public=true` deliberately, and only for content
  that is meant to be public.
- To keep a page inside `{wiki_dir}/` private, give it one of these tags: {tags}
  (frontmatter `tags: [{first_tag}]` or `#{first_tag}` in the text). A private tag always wins.
- Never copy private material (the `raw/` folder, private pages) into a public page.

## Workflows
**Ingest** a source: read it, discuss the takeaways with the user, write a summary page, update every page it
affects, add the new page to the index, append an entry to the log.

**Answer** a question: open `{wiki_dir}/index.md`, read the relevant pages, answer with links to them. If the
answer is worth keeping, write it back into the wiki as a new page.

**Lint** now and then: call `obsidian_lint`, fix broken links, link orphan pages, add missing `sources`,
reconcile contradictions. `obsidian_recent_changes` shows what was touched lately.
""",
            "raw/README.md": """---
title: Raw sources
---
# Raw sources

Put source material here (articles, transcripts, notes converted to Markdown). The agent reads it and never
changes it. This folder is private.
""",
        }


OBSIDIAN = VaultProfile(kind="obsidian", label="Obsidian 볼트", description="Obsidian 앱에서 편집하는 볼트. 노트별로 공개를 선택합니다(기본 비공개).")
LLM_WIKI = LlmWikiProfile(
    kind="llm_wiki", label="LLM 위키", requires_sources=True,
    description="에이전트가 쓰고 가꾸는 위키. 기본 비공개이고 위키 폴더만 공개하며, 비공개 태그가 붙은 페이지는 그 안에서도 비공개입니다.",
)
PROFILES = {profile.kind: profile for profile in (OBSIDIAN, LLM_WIKI)}
KINDS = tuple(PROFILES)  # one list of kinds: adding a profile adds the kind


def profile_for(kind: str) -> VaultProfile:
    try:
        return PROFILES[kind]
    except KeyError:
        raise ProfileError(f"알 수 없는 볼트 종류입니다: {kind!r}") from None
