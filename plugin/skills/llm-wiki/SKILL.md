---
name: llm-wiki
description: Maintain an LLM wiki kept in the user's obsidian-share vault (a vault of kind llm_wiki): ingest sources into interlinked wiki pages, keep index.md and log.md current, answer questions from the wiki, and health-check it with obsidian_lint. Use when the user asks to ingest or summarise a source into the wiki, update the wiki, query the knowledge base, or lint it.
---

# Maintaining an LLM wiki

An LLM wiki is a vault of kind `llm_wiki` (see `obsidian_vault_status`: `kind`, `wiki_dir`). Raw sources live
outside the wiki folder (for example `raw/`); **you** write and maintain the interlinked pages inside it.
Read `SCHEMA.md` at the vault root first: it is the owner's contract for this wiki and wins over this skill.

## Publishing: the part to be careful about
Everything inside the wiki folder (default `wiki/`) is **public on the website**, except pages that carry one
of the vault's private tags. `obsidian_vault_status` returns `publication: {public_folder, private_tags}`:
read it first, it is the authority for this vault. Everything outside the wiki folder (`raw/`, `SCHEMA.md`,
notes) is private, whatever its frontmatter says.
- Creating or changing a page under the wiki folder therefore publishes it, so the server asks for
  `confirm_public=true`. Pass it **deliberately**, only for content meant to be public. Never use it to get
  past the error without checking the content.
- Put one of the vault's private tags (from `publication.private_tags`) in `tags:` or in the text for anything
  that must stay hidden inside the wiki folder. Never copy private material into a public page: lint cannot
  detect that, you must check. Do not link public pages to private ones: the link is dead on the website, and
  `obsidian_lint` reports it as `public_links_to_private`.

## Operations
1. **Ingest** a source: read it (`obsidian_read_note`), write or update the pages it affects, link them with
   standard Markdown links (`[Title](relative/path.md)`), and list the origin in frontmatter
   `sources: [raw/file.md]`. Then add a line to the wiki folder's `log.md` (`obsidian_append_to_note`) and refresh
   its `index.md`.
2. **Query**: `obsidian_search_notes` / `obsidian_list_notes`, read the pages, answer with links to them. If the
   answer is worth keeping, file it as a new page.
3. **Lint** regularly: `obsidian_lint` reports orphans, broken links, pages without `sources`, pages hidden by
   private tags, public pages linking to private ones and duplicate titles. Fix what is wrong; do not silence it.
4. **Review**: `obsidian_recent_changes` (what changed lately, by whom, whether each file is public) and
   `obsidian_note_history` (one page's history, following renames).

## Writing rules
- Updating an existing page: read it, then `obsidian_update_note` with the full content and `expected_sha`;
  on `Conflict` read again and merge. Prefer `obsidian_append_to_note` for logs.
- Moving a page: `obsidian_move_note` rewrites links to it for you.
- One topic per page, a clear first-level title, links to related pages, no orphans.
