# Changelog

## Unreleased

- OAuth 2.1 authorization server for MCP clients that cannot send a static Bearer token (ChatGPT), off unless `OAUTH_ENABLED=1`: dynamic client registration restricted to an allowlist of redirect URIs, PKCE `S256` only, a console-login consent page (scopes and vaults chosen by the administrator), 1-hour access tokens that are ordinary MCP tokens, rotating 30-day refresh tokens (a replayed one revokes the grant; revoking the token in the console ends it). `OAUTH_CONSENT_ORIGIN`, `OAUTH_EXTRA_REDIRECT_URIS`; `./run.sh --funnel` opens the OAuth endpoints too.
- Pull on demand: the MCP tool `obsidian_sync` (a `read` token may call it; same logic as the console's "지금 동기화"; audited as `mcp.vault_synced`) and `./run.sh --pull`, which sends SIGUSR1 to the running server so every sync loop pulls now.
- `deploy/launchd/`: a LaunchAgent example that starts `run.sh` at login and restarts it if it dies (README: macOS autostart).
- Sidebar tree: the folders a reader opened or closed are remembered across pages, the current note is highlighted (its folders are opened), and the sidebar's scroll position is kept (`static/js/sidebar.js`).
- `EXTRA_ORIGINS`: extra origins trusted like `BASE_URL` (console CSRF check and the MCP Host/Origin check), e.g. a tailnet-only console address next to a public Funnel `BASE_URL`.
- `run.sh`: starts the server with the `gh` token as the git PAT; `--funnel` publishes only `/mcp` through Tailscale Funnel and serves the whole app tailnet-only on `:8443`; `--funnel-off` removes it.

## 0.1.0

First release. MIT License. An unofficial project: not affiliated with Obsidian, Anthropic or OpenAI.

**Site and console**
- Public read-only site: graph, Markdown pages with wikilinks, standard Markdown links and images, search, themes (four presets, light/dark).
- Admin console (Korean): vaults (existing clone or clone from an `https://` URL), publish rules with a live preview, sync settings, themes, users (admin / operator), MCP tokens, audit log.
- Two vault kinds: **Obsidian** (opt-in per note) and **LLM wiki** (only the wiki folder is public; private tags configurable; optional starter template).
- A note is public only when a rule says so, and **private always wins**; private and missing pages are indistinguishable to visitors.
- Git tokens from a secret file or `GIT_PAT_<SLUG>`/`GIT_PAT` are sent only to hosts listed in `GIT_PAT_ALLOWED_HOSTS` (fail closed); a token typed in the console is stored together with its host (the folder's remote for a vault without an address) and is released only to that host; a token with no recorded host is not used, and it is dropped when the host or a local vault's folder changes.

**MCP** (streamable HTTP, per-token scopes and vault ranges)
- Read, search, create, update (`expected_sha`), append, move (links are rewritten and each edit is proven with the renderer's own parser), delete, set visibility, recent changes, note history and lint.
- `confirm_public` guard: a write that would publish a note must say so.

**Sync**
- Git is the single source of truth: periodic pull, debounced push, commits authored per token, external edits followed within about a second (`watch_external`), conflicts reported instead of resolved silently.
- Remotes are `https://` with an access token (PAT). **ssh remotes are not supported yet.**

**Operations**
- One worker process. SQLite with automatic, backed-up migrations (a database from a newer release is refused).
- Docker + Caddy layout; rate limits for the site and MCP; structured log lines; clean shutdown that stops running git commands.

**Known limits**
- The Docker image was written and reviewed but never built on the author's machine (no Docker daemon there). `.github/workflows/ci.yml` builds it and checks `/healthz`: run it before relying on the image.
- Notes above 300,000 characters (or with more than 20,000 `[`) are not read by the Markdown parser: their body is not searchable by visitors, their tags and embeds cannot publish anything, and `move_note` reports their links instead of rewriting them.
