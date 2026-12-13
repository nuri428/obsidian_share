"""One log format for the whole process (the application, uvicorn, git, FastMCP)."""

from __future__ import annotations

import logging
import sys

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def configure_logging(level: str = "INFO") -> None:
    """Timestamp, level and logger name on every line, to stderr (what ``docker logs`` shows). uvicorn is run with
    ``log_config=None`` so its access and error lines come through here too."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(FORMAT))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    quiet = max(logging.getLevelNamesMapping().get(level, logging.INFO), logging.WARNING)
    for noisy in ("fastmcp", "FastMCP", "mcp", "httpx", "httpcore", "watchfiles"):
        logging.getLogger(noisy).setLevel(quiet)  # their INFO lines are protocol chatter, not operator information
