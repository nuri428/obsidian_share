# obsidian-vault plugin

> Unofficial. Not affiliated with, sponsored by or endorsed by Obsidian, Anthropic or OpenAI.

Connects Claude Code or Codex to your own obsidian-share server.

## 1. Get a token
Console -> **MCP 토큰** -> pick scopes (`read`; `write` only if you are an administrator) and the vaults it may
use -> copy the token (it is shown once).

## 2. Claude Code
```bash
export OBSIDIAN_SHARE_URL="https://vault.example.com"     # no trailing slash
export OBSIDIAN_SHARE_TOKEN="osk_..."
claude --plugin-dir ./plugin                               # or install it from your marketplace
```
The plugin registers the MCP server `obsidian` (tools appear as `obsidian_*`) and two skills: `obsidian-vault` (read, search and
edit notes) and `llm-wiki` (maintain an LLM wiki: ingest sources, keep index and log, lint). Use `llm-wiki` only with a vault of kind
*LLM 위키*: writing under its wiki folder publishes the page, which the skill explains.
Without the plugin: `claude mcp add --transport http obsidian "$OBSIDIAN_SHARE_URL/mcp" --header "Authorization: Bearer $OBSIDIAN_SHARE_TOKEN"`.

## 3. Codex
Copy `codex/config.toml.example` into `~/.codex/config.toml`, export `OBSIDIAN_SHARE_TOKEN`, and paste
`codex/AGENTS.md.snippet` into your `AGENTS.md`.

## Check it works
Ask: "list my vaults". Revoking the token in the console cuts access on the very next call.
