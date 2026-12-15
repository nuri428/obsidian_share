---
name: obsidian-vault
description: Read, search, create and edit notes in the user's Obsidian vault via the obsidian MCP server (obsidian_* tools). Use when the user asks to find, summarise, write, append to, move, delete or publish notes, or mentions their vault, notes, wikilinks or Obsidian.
---

# Working with the user's Obsidian vault

The vault lives in git and is served by the user's own obsidian-share server. You reach it through the
`obsidian_*` MCP tools. Every write becomes a git commit signed "<token name> via MCP", so the user can always
review or revert it.

**Fresh data**: the server pulls from git on its own about once a minute. When the user says they just changed
something in Obsidian or on GitHub, call `obsidian_sync` first (it pulls now and never discards local work), then read.

## You can see everything, the website cannot
The tools cover **all** notes, public and private. Each note reports `visibility: {public, reason}`, which is
what an anonymous visitor of the website would see. Never copy private content into a note that is (or will
become) public unless the user asked for exactly that.

## Workflow
1. **Find**: `obsidian_search_notes` (text in titles, paths, tags, bodies) or `obsidian_list_notes`
   (`folder`, `tag`, `visibility`; paginated: while `has_more` is true pass `next_cursor` as `cursor`).
2. **Read**: `obsidian_read_note` returns `content`, `sha`, `frontmatter`, `tags`, `outlinks`, `backlinks`.
   Follow `[[wikilinks]]` by reading the linked paths; use `obsidian_get_links` for the neighbourhood.
3. **Write** (needs a token with the `write` scope):
   - Add something: `obsidian_append_to_note` (optionally under a `heading`). Safe against concurrent edits.
   - Change existing text: `obsidian_update_note` with the **full new content** and `expected_sha` from the
     read you just did. On `Conflict`, read again, merge, retry. Never retry with a guessed sha.
   - New note: `obsidian_create_note` (it never overwrites). Paths are vault-relative and end in `.md`.
   - Rename/move: `obsidian_move_note` fixes `[[links]]` in other notes in the same commit.
   - Remove: `obsidian_delete_note` (recoverable from git; pass `expected_sha` when you just read it).
4. **Report** what you changed: path, and the `commit` id from the result.

## Publishing is a deliberate act
A note is public only when it opts in (`publish: true` in its frontmatter or a public tag such as `#public`);
`publish: false`, `#private` and `#draft` always win. A write that would turn a private note public is refused
until you pass `confirm_public=true`. **Only set it when the user explicitly asked to publish.** Use
`obsidian_set_visibility` to flip the flag; read the `warning` in the result: a private tag can still keep the
note private.

## Conventions to keep
- Link with `[[Note Name]]`, `[[folder/Note|alias]]`, `[[Note#Heading]]`; embeds with `![[Note]]`.
- Keep existing frontmatter keys; add `tags: [...]` rather than inventing new fields.
- Note names may not contain `| # ^ [ ]`. Keep notes under 2 MB.
- Do not invent paths: search or list first. Do not edit `.obsidian/` or `.git/` (the server refuses).

## When something fails
Errors say what to do next. `Conflict` -> re-read and retry. `Vault ... not found` -> call `obsidian_list_vaults`.
`This token has no 'write' scope` -> tell the user; do not look for workarounds. `The vault is busy synchronising`
-> wait a few seconds and retry. `cannot be modified right now` -> the vault is read-only; tell the user.
If a vault has several choices and no default, pass `vault` explicitly.
