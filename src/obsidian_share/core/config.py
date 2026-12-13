"""Bootstrap settings from the environment.

Only what is needed to start (secret key, data directory, public URL, first-run token, vault roots)
lives here. Everything an admin can change at runtime (git URLs, sync intervals, theme, rules,
users, tokens) lives in the database and is edited through the admin console.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MIN_SECRET_LENGTH = 32
MIN_DISTINCT_CHARS = 10
_PLACEHOLDERS = ("change", "secret", "password", "example", "default", "todo", "replace", "your-", "xxxx")


MIN_SETUP_TOKEN_LENGTH = 16


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    secret_key: SecretStr
    secret_key_previous: tuple[SecretStr, ...] = ()
    data_dir: Path = Path("./data")
    base_url: str = "http://localhost:8000"
    setup_token: SecretStr | None = None
    vaults_root: Path | None = None
    vault_path: Path | None = None
    trusted_proxies: str = ""
    # Requests per minute; 0 switches a limit off. Bursts are a quarter of the minute (at least 3).
    rate_limit_public_per_minute: int = Field(default=240, ge=0, description="page views and graph API, per client address")
    rate_limit_search_per_minute: int = Field(default=30, ge=0, description="/api/search, per client address")
    rate_limit_mcp_read_per_minute: int = Field(default=120, ge=0, description="MCP read tools, per token")
    rate_limit_mcp_write_per_minute: int = Field(default=30, ge=0, description="MCP write tools, per token")
    rate_limit_mcp_ip_per_minute: int = Field(default=600, ge=0, description="all /mcp requests, per client address")

    @field_validator("setup_token", mode="before")
    @classmethod
    def _setup_token_not_blank(cls, value: object) -> object:
        """``SETUP_TOKEN=`` (empty) must DISABLE setup, never match an empty guess."""
        if value is None:
            return None
        raw = value.get_secret_value() if isinstance(value, SecretStr) else str(value)
        if not raw.strip():
            return None
        if len(raw) < MIN_SETUP_TOKEN_LENGTH:
            raise ValueError(f"SETUP_TOKEN must be at least {MIN_SETUP_TOKEN_LENGTH} characters (or unset to disable setup)")
        return value

    @field_validator("secret_key")
    @classmethod
    def _strong_secret(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        if len(raw) < MIN_SECRET_LENGTH:
            raise ValueError(f"SECRET_KEY must be at least {MIN_SECRET_LENGTH} characters")
        if any(word in raw.lower() for word in _PLACEHOLDERS) or len(set(raw)) < MIN_DISTINCT_CHARS:
            raise ValueError("SECRET_KEY looks like a placeholder; generate a random one")
        return value

    @field_validator("base_url")
    @classmethod
    def _valid_base_url(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname or re.search(r"\s", value):
            raise ValueError("BASE_URL must be an http(s) URL with a host")
        return value.rstrip("/")

    @field_validator("data_dir")
    @classmethod
    def _expand(cls, value: Path) -> Path:
        return value.expanduser()

    @property
    def cookie_secure(self) -> bool:
        return self.base_url.startswith("https://")

    @property
    def session_cookie_name(self) -> str:
        # __Host- pins the cookie to this exact host over HTTPS (no Domain, Path=/), which stops
        # sibling subdomains from planting or shadowing it. Browsers reject it without Secure.
        return "__Host-session" if self.cookie_secure else "session"

    @property
    def db_url(self) -> str:
        return f"sqlite:///{self.data_dir / 'app.db'}"
