"""Bootstrap settings from the environment.

Only what is needed to start (secret key, data directory, public URL, first-run token, vault roots)
lives here. Everything an admin can change at runtime (git URLs, sync intervals, theme, rules,
users, tokens) lives in the database and is edited through the admin console.
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from typing import Self
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MIN_SECRET_LENGTH = 32
MIN_DISTINCT_CHARS = 10
_PLACEHOLDERS = ("change", "secret", "password", "example", "default", "todo", "replace", "your-", "xxxx")


MIN_SETUP_TOKEN_LENGTH = 16
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    secret_key: SecretStr
    secret_key_previous: tuple[SecretStr, ...] = ()
    data_dir: Path = Path("./data")
    base_url: str = "http://localhost:8000"
    # Extra origins (comma-separated) allowed besides BASE_URL, e.g. a tailnet-only console address when
    # BASE_URL is the public Funnel address. They are trusted exactly like BASE_URL: list only addresses you control.
    extra_origins: str = ""
    # OAuth 2.1 authorization server for MCP clients that cannot send a static Bearer token (ChatGPT). Off by default:
    # nothing OAuth-related is mounted unless you switch it on. The access tokens it issues are ordinary MCP tokens.
    oauth_enabled: bool = False
    # Origin that serves the consent page (it needs the console login), e.g. a tailnet-only https://host:8443 next to a
    # public Funnel BASE_URL. Must be BASE_URL or one of EXTRA_ORIGINS. Empty = BASE_URL.
    oauth_consent_origin: str = ""
    # Redirect URIs (comma-separated, exact) a client may register besides the built-in ChatGPT ones. https only,
    # or http://localhost / http://127.0.0.1 for local tools.
    oauth_extra_redirect_uris: str = ""
    setup_token: SecretStr | None = None
    vaults_root: Path | None = None
    vault_path: Path | None = None
    trusted_proxies: str = ""
    log_level: str = "INFO"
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

    @field_validator("extra_origins")
    @classmethod
    def _valid_extra_origins(cls, value: str) -> str:
        entries = [part.strip() for part in value.split(",") if part.strip()]
        for entry in entries:
            parts = urlsplit(entry)
            if parts.scheme not in {"http", "https"} or not parts.hostname or parts.path not in {"", "/"} or parts.query or parts.fragment or re.search(r"\s", entry):
                raise ValueError(f"EXTRA_ORIGINS: {entry!r} must be an origin like https://host[:port] (no path)")
        return ",".join(entry.rstrip("/") for entry in entries)

    @field_validator("oauth_consent_origin")
    @classmethod
    def _valid_consent_origin(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value:
            return ""
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.path or parts.query or parts.fragment or re.search(r"\s", value):
            raise ValueError("OAUTH_CONSENT_ORIGIN must be an origin like https://host[:port] (no path)")
        return value

    @field_validator("oauth_extra_redirect_uris")
    @classmethod
    def _valid_extra_redirects(cls, value: str) -> str:
        entries = [part.strip() for part in value.split(",") if part.strip()]
        for entry in entries:
            parts = urlsplit(entry)
            local = parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1"}
            if not (parts.scheme == "https" or local) or not parts.hostname or parts.fragment or re.search(r"\s", entry):
                raise ValueError(f"OAUTH_EXTRA_REDIRECT_URIS: {entry!r} must be an https:// URI (or http://localhost / http://127.0.0.1)")
        return ",".join(entries)

    @model_validator(mode="after")
    def _consent_origin_is_trusted(self) -> Self:
        if self.oauth_consent_origin and self.oauth_consent_origin not in self.allowed_origins:
            raise ValueError("OAUTH_CONSENT_ORIGIN must be BASE_URL or one of EXTRA_ORIGINS (the console only accepts those origins)")
        return self

    @property
    def oauth_consent_base(self) -> str:
        return self.oauth_consent_origin or self.base_url

    @property
    def oauth_redirect_allowlist(self) -> tuple[str, ...]:
        return tuple(entry for entry in self.oauth_extra_redirect_uris.split(",") if entry)

    @field_validator("trusted_proxies")
    @classmethod
    def _valid_proxies(cls, value: str) -> str:
        for part in (p.strip() for p in value.split(",") if p.strip()):
            try:
                ipaddress.ip_network(part, strict=False)
            except ValueError:
                raise ValueError(f"TRUSTED_PROXIES: {part!r} is not an IP address or a CIDR range (hostnames are not allowed)") from None
        return value

    @field_validator("log_level")
    @classmethod
    def _valid_log_level(cls, value: str) -> str:
        level = value.strip().upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
            raise ValueError("LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR")
        return level

    @field_validator("data_dir")
    @classmethod
    def _expand(cls, value: Path) -> Path:
        return value.expanduser()

    @property
    def allowed_origins(self) -> tuple[str, ...]:
        """The origins a browser may come from: BASE_URL, and (only when BASE_URL itself is loopback) its
        loopback aliases, so ``http://127.0.0.1:8000`` and ``http://localhost:8000`` both work on a laptop."""
        parts = urlsplit(self.base_url)
        origins = [f"{parts.scheme}://{parts.netloc}"]
        if parts.hostname in _LOOPBACK:
            port = f":{parts.port}" if parts.port else ""
            origins += [f"{parts.scheme}://{host}{port}" for host in ("localhost", "127.0.0.1", "[::1]")]
        origins += [entry for entry in self.extra_origins.split(",") if entry]
        return tuple(dict.fromkeys(origins))

    @property
    def allowed_hosts(self) -> tuple[str, ...]:
        return tuple(origin.split("://", 1)[1] for origin in self.allowed_origins)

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
