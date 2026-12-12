"""Command line entry point.

``serve`` runs the public site against a local vault directory. The DB-backed multi-vault
service (admin console, MCP) is wired in later stages.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.visibility import DefaultPolicy, PublishRules
from obsidian_share.web.site import SiteSettings, StaticSiteProvider, VaultView


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="obsidian-share")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="serve a local vault as a public read-only site")
    serve.add_argument("--vault", default=os.environ.get("VAULT_PATH"), help="vault directory (or $VAULT_PATH)")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--policy", choices=("opt_in", "opt_out"), default="opt_in")
    serve.add_argument("--title", default="Obsidian Share")
    serve.add_argument("--preset", default="obsidian")
    serve.add_argument("--accent", default="#7c3aed")
    return parser


def build_provider(args: argparse.Namespace) -> StaticSiteProvider:
    root = Path(args.vault).expanduser().resolve()
    if not root.is_dir():
        raise SystemExit(f"vault directory not found: {root}")
    policy: DefaultPolicy = args.policy
    index = VaultIndex.build(root, PublishRules(default_policy=policy))
    return StaticSiteProvider(
        vaults={"main": VaultView(slug="main", name=root.name, index=index)},
        default_slug="main",
        site=SiteSettings(site_title=args.title, preset=args.preset, accent_color=args.accent),
    )


def main(argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if args.command == "serve":
        if not args.vault:
            raise SystemExit("--vault or $VAULT_PATH is required")
        import uvicorn

        from obsidian_share.app import create_app

        uvicorn.run(create_app(build_provider(args)), host=args.host, port=args.port)
        return
    sys.exit(2)
