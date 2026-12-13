"""Command line entry point.

``serve`` runs the public site against a local vault directory. Without ``--sync`` it only reads
the directory (no git is ever executed). With ``--sync`` the vault is loaded through the
``VaultRegistry``: an existing clone is adopted in place and pulled/pushed in the background,
subject to every safety check (a hostile or unsyncable repo is served read-only instead).
``run`` is the production entry point: database, admin console and MCP, configured by environment variables.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from obsidian_share.sync.gitcmd import GitRunner
from obsidian_share.sync.settings import SYNC_OWNERS, SyncSettings
from obsidian_share.vault.config import VaultConfig
from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.registry import VaultRegistry
from obsidian_share.vault.source import SourceError
from obsidian_share.vault.visibility import DefaultPolicy, PublishRules
from obsidian_share.web.registry_site import RegistrySiteProvider
from obsidian_share.web.site import SiteSettings, StaticSiteProvider, VaultView


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="obsidian-share")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run the full service (admin console, database, sync) from the environment")
    run.add_argument("--host", default="127.0.0.1")
    run.add_argument("--port", type=int, default=8000)
    serve = sub.add_parser("serve", help="serve a local vault as a public read-only site")
    serve.add_argument("--vault", default=os.environ.get("VAULT_PATH"), help="vault directory (or $VAULT_PATH)")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--policy", choices=("opt_in", "opt_out"), default="opt_in")
    serve.add_argument("--title", default="Obsidian Share")
    serve.add_argument("--preset", default="obsidian")
    serve.add_argument("--accent", default="#7c3aed")
    serve.add_argument("--sync", action="store_true", help="adopt the vault's git clone and sync it in the background")
    serve.add_argument("--branch", default="main")
    serve.add_argument("--sync-owner", choices=SYNC_OWNERS, default="server")
    serve.add_argument("--pull-interval", type=float, default=60.0)
    serve.add_argument("--data-dir", default="./data", help="where git homes and clones live (with --sync)")
    serve.add_argument(
        "--insecure-allow-local-remotes",
        action="store_true",
        help="DEVELOPMENT ONLY: allow file:// and local-path remotes (disables the https/ssh-only policy)",
    )
    return parser


def _site(args: argparse.Namespace) -> SiteSettings:
    return SiteSettings(site_title=args.title, preset=args.preset, accent_color=args.accent)


def _vault_root(args: argparse.Namespace) -> Path:
    root = Path(args.vault).expanduser().resolve()
    if not root.is_dir():
        raise SystemExit(f"vault directory not found: {root}")
    return root


def build_provider(args: argparse.Namespace) -> StaticSiteProvider:
    """Read-only serving of a directory: no git, no background work."""
    root = _vault_root(args)
    policy: DefaultPolicy = args.policy
    index = VaultIndex.build(root, PublishRules(default_policy=policy))
    return StaticSiteProvider(
        vaults={"main": VaultView(slug="main", name=root.name, index=index)},
        default_slug="main",
        site=_site(args),
    )


def build_registry(args: argparse.Namespace) -> tuple[VaultRegistry, RegistrySiteProvider]:
    """Sync mode: the vault goes through the same safety checks the production service uses."""
    root = _vault_root(args)
    policy: DefaultPolicy = args.policy
    data_dir = Path(args.data_dir).expanduser().resolve()
    extra: dict[str, Any] = {}
    if args.insecure_allow_local_remotes:
        sys.stderr.write("WARNING: local/file git remotes are allowed (development only)\n")
        extra = {
            "runner_factory": lambda slug: GitRunner(home=data_dir / "git" / slug, allowed_protocols="file:https:ssh"),
            "url_validator": lambda url: url,
        }
    registry = VaultRegistry(data_dir=data_dir, allowed_roots=[root.parent], **extra)
    config = VaultConfig(
        slug="main",
        name=root.name,
        source_type="local",
        local_path=root,
        branch=args.branch,
        rules=PublishRules(default_policy=policy),
        sync=SyncSettings(sync_owner=args.sync_owner, pull_interval=args.pull_interval),
    )
    try:
        runtime = registry.add_blocking(config)
    except SourceError as exc:
        raise SystemExit(f"cannot load the vault: {exc.public_message}") from None
    if runtime.read_only_reason:
        sys.stderr.write(f"note: serving read-only, sync disabled: {runtime.read_only_reason}\n")
    return registry, RegistrySiteProvider(registry, lambda: _site(args))


def run_service(args: argparse.Namespace) -> None:
    """The production entry point: settings come from the environment / .env (SECRET_KEY, DATA_DIR,
    BASE_URL, SETUP_TOKEN, VAULTS_ROOT, VAULT_PATH). Always ONE worker: the index and the sync
    loops live in this process."""
    import uvicorn
    from pydantic import ValidationError
    from pydantic_settings.exceptions import SettingsError

    from obsidian_share.app_factory import create_production_app
    from obsidian_share.core.config import AppSettings
    from obsidian_share.core.logging import configure_logging
    from obsidian_share.db.migrate import DatabaseTooNewError

    try:
        settings = AppSettings()  # type: ignore[call-arg]
    except ValidationError as exc:
        # the variable name as the operator writes it (SECRET_KEY), not the field path
        problems = "; ".join(f"{str(e['loc'][0]).upper() if e['loc'] else 'settings'}: {e['msg']}" for e in exc.errors())
        raise SystemExit(f"invalid configuration: {problems}") from None
    except SettingsError as exc:
        raise SystemExit(f"invalid configuration: {exc}") from None
    configure_logging(settings.log_level)
    try:
        app = create_production_app(settings)
    except DatabaseTooNewError as exc:
        raise SystemExit(str(exc)) from None
    # proxy_headers=False: uvicorn would otherwise believe X-Forwarded-For from 127.0.0.1 and overwrite the client
    # address BEFORE the app sees it, which defeats TRUSTED_PROXIES (a visitor could forge any address and escape
    # the login lockout and the rate limits). The app reads the header itself, only from configured proxies.
    uvicorn.run(app, host=args.host, port=args.port, workers=1, proxy_headers=False, log_config=None)


def main(argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if args.command == "run":
        run_service(args)
        return
    if args.command != "serve":
        sys.exit(2)
    if not args.vault:
        raise SystemExit("--vault or $VAULT_PATH is required")
    import uvicorn

    from obsidian_share.app import create_app

    if args.sync:
        registry, provider = build_registry(args)
        app = create_app(provider, lifespan_hooks=registry)
    else:
        app = create_app(build_provider(args))
    uvicorn.run(app, host=args.host, port=args.port, proxy_headers=False)
