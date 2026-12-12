"""Helpers that build real git repositories for sync tests (bare origin + clones)."""

from __future__ import annotations

from pathlib import Path

from obsidian_share.sync.gitcmd import GitRunner

IDENT = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.com")


def make_runner(tmp_path: Path) -> GitRunner:
    return GitRunner(home=tmp_path / "home", allowed_protocols="file:https:ssh")


def make_origin(tmp_path: Path, runner: GitRunner, files: dict[str, str] | None = None) -> Path:
    """Bare origin on branch `main` with one seed commit."""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    runner.run(origin, "init", "-q", "--bare")
    runner.run(origin, "symbolic-ref", "HEAD", "refs/heads/main")
    seed = tmp_path / "seed"
    seed.mkdir()
    runner.run(seed, "init", "-q")
    runner.run(seed, "symbolic-ref", "HEAD", "refs/heads/main")
    for rel, text in (files or {"a.md": "a1\n"}).items():
        target = seed / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        runner.run(seed, "add", "--", rel)
    runner.run(seed, *IDENT, "commit", "-qm", "seed", "--no-verify")
    runner.run(seed, "remote", "add", "origin", str(origin))
    runner.run(seed, "push", "-q", "origin", "main")
    return origin


def clone(tmp_path: Path, runner: GitRunner, origin: Path, name: str) -> Path:
    dest = tmp_path / name
    runner.run(None, "clone", "-q", str(origin), str(dest))
    return dest


def commit_push(runner: GitRunner, repo: Path, rel: str, text: str, message: str = "plugin edit") -> None:
    """Behave like the Obsidian Git plugin: pull, then write, commit and push from another clone."""
    runner.run(repo, *IDENT, "pull", "-q", "--rebase", "origin", "main")
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    runner.run(repo, "add", "--", rel)
    runner.run(repo, *IDENT, "commit", "-qm", message, "--no-verify")
    runner.run(repo, "push", "-q", "origin", "main")


def head(runner: GitRunner, repo: Path) -> str:
    return runner.run(repo, "rev-parse", "HEAD").stdout.strip()
