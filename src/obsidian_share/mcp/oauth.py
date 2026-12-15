"""OAuth 2.1 authorization server for MCP clients that cannot send a static Bearer token (ChatGPT).

The protocol itself (metadata, PKCE ``S256`` checks, exact redirect-URI matching, error bodies, the ``WWW-Authenticate``
pointer on a 401) is done by the MCP SDK through FastMCP's ``OAuthProvider``. This class only supplies the storage and the
policy, and keeps one rule: **an OAuth access token is an ordinary MCP token** (``osk_...``, made by ``TokenService``). So
``/mcp`` authorises it exactly like a token typed into the console: scopes, vault range, expiry, revocation, a demoted or
deactivated owner. The console lists it, and revoking it there also ends the grant that renews it.

Policy
* clients register themselves (RFC 7591) but only with redirect URIs on an allowlist (ChatGPT's, plus
  ``OAUTH_EXTRA_REDIRECT_URIS``): an open registry would turn the consent page into a token-theft endpoint
* only a logged-in console user can consent; they choose the scopes and the vaults (``write`` needs an administrator)
* authorization codes live in memory for five minutes and are single-use (a failed attempt burns the code)
* access tokens last an hour; refresh tokens last 30 days, are stored as hashes and rotate on every use; presenting a
  rotated-away refresh token revokes the whole grant
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from fastmcp.server.auth import AccessToken, OAuthProvider
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.provider import (
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.routes import build_metadata, cors_middleware
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker
from starlette.routing import Route

from obsidian_share.admin.audit import AuditService
from obsidian_share.admin.tokens import TokenError as TokenServiceError
from obsidian_share.admin.tokens import TokenService
from obsidian_share.core.config import AppSettings
from obsidian_share.core.security import hash_token
from obsidian_share.db.models import ApiToken, OAuthClient, OAuthGrant, User, utcnow
from obsidian_share.mcp.auth import TokenAuth

log = logging.getLogger(__name__)

# the redirect URIs ChatGPT uses: a fixed one (when the server identifies itself with RFC 9207 `iss`) or one per connector
CHATGPT_REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
CHATGPT_CALLBACK = re.compile(r"^https://chatgpt\.com/connector/oauth/[A-Za-z0-9_-]{1,100}$")

GRANTABLE_SCOPES = ("read", "write")
SUPPORTED_SCOPES = (*GRANTABLE_SCOPES, "offline_access")  # offline_access: "give me a refresh token", always granted
ACCESS_TTL = timedelta(hours=1)
REFRESH_TTL = timedelta(days=30)
GRANT_MAX_AGE = timedelta(days=180)  # a refresh chain cannot be renewed forever: after this the user consents again
CODE_TTL = 300.0
PENDING_TTL = 600.0
MAX_CLIENTS = 100
MAX_PENDING = 200
MAX_CODES = 500
REFRESH_PREFIX = "osr_"


@dataclass
class Pending:
    """An authorization request that passed the SDK's checks and now waits for a console user to decide."""

    client: OAuthClientInformationFull
    params: AuthorizationParams
    requested: list[str]
    created: float = field(default_factory=time.monotonic)

    @property
    def client_name(self) -> str:
        return (self.client.client_name or "").strip()[:100] or "이름 없는 클라이언트"


@dataclass
class _CodeRecord:
    code: AuthorizationCode
    user_id: str
    scopes: list[str]
    vault_slugs: list[str]
    loaded: bool = False


class ConsentError(ValueError):
    """The consent form was refused; the message is safe to show to the administrator."""


def redirect_allowed(uri: str, extra: tuple[str, ...]) -> bool:
    return uri == CHATGPT_REDIRECT or bool(CHATGPT_CALLBACK.match(uri)) or uri in extra


class ObsidianOAuthProvider(OAuthProvider):
    def __init__(
        self,
        *,
        settings: AppSettings,
        tokens: TokenService,
        factory: sessionmaker[Session],
        audit: AuditService,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        super().__init__(
            base_url=settings.base_url,
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=list(SUPPORTED_SCOPES), default_scopes=["read"],
            ),
            revocation_options=RevocationOptions(enabled=True),
        )
        self._settings = settings
        self._tokens = tokens
        self._factory = factory
        self._audit = audit
        self._clock = clock
        self._static = TokenAuth(tokens)
        self._lock = threading.Lock()
        self._pending: dict[str, Pending] = {}
        self._codes: dict[str, _CodeRecord] = {}
        self._resources = {settings.base_url, f"{settings.base_url}/mcp"}

    def get_routes(self, mcp_path: str | None = None) -> list[Route]:
        """The SDK's routes, with one correction: its discovery document says the token endpoint takes client secrets
        (``client_secret_post/basic``) and never mentions ``none``. This server only knows public PKCE clients (a
        registration asking for anything else is refused), so the document must say exactly that."""
        routes: list[Route] = []
        for route in super().get_routes(mcp_path):
            if isinstance(route, Route) and route.path == "/.well-known/oauth-authorization-server":
                metadata = build_metadata(
                    self.base_url, self.service_documentation_url,  # type: ignore[arg-type]
                    self.client_registration_options or ClientRegistrationOptions(), self.revocation_options or RevocationOptions(),
                )
                if self.issuer_url is not None:
                    metadata.issuer = self.issuer_url
                metadata.token_endpoint_auth_methods_supported = ["none"]
                if metadata.revocation_endpoint is not None:
                    metadata.revocation_endpoint_auth_methods_supported = ["none"]
                route = Route(
                    path=route.path, endpoint=cors_middleware(MetadataHandler(metadata).handle, ["GET", "OPTIONS"]),
                    methods=route.methods or ["GET", "OPTIONS"], name=route.name, include_in_schema=route.include_in_schema,
                )
            routes.append(route)
        return routes

    # ---- clients (RFC 7591) --------------------------------------------------------------------------------------
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        def load() -> OAuthClientInformationFull | None:
            with self._factory() as session:
                row = session.get(OAuthClient, client_id)
                return None if row is None else OAuthClientInformationFull.model_validate(row.info)

        return await asyncio.to_thread(load)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        extra = self._settings.oauth_redirect_allowlist
        for uri in client_info.redirect_uris or []:
            if not redirect_allowed(str(uri), extra):
                raise RegistrationError(
                    "invalid_redirect_uri",
                    "This server only registers clients whose redirect URIs are on its allowlist (ChatGPT's, or OAUTH_EXTRA_REDIRECT_URIS).",
                )
        if client_info.token_endpoint_auth_method not in (None, "none"):
            raise RegistrationError("invalid_client_metadata", "Only public clients (token_endpoint_auth_method=none, PKCE) are supported.")
        if not client_info.client_id:
            raise RegistrationError("invalid_client_metadata", "No client_id was generated.")
        client_id = client_info.client_id

        def store() -> bool:
            with self._factory() as session:
                if (session.scalar(select(func.count()).select_from(OAuthClient)) or 0) >= MAX_CLIENTS:
                    # make room by dropping the oldest clients that were never consented to
                    idle = list(session.scalars(
                        select(OAuthClient.client_id).where(~OAuthClient.client_id.in_(select(OAuthGrant.client_id)))
                        .order_by(OAuthClient.created_at).limit(MAX_CLIENTS // 4)
                    ))
                    if not idle:
                        return False
                    session.execute(delete(OAuthClient).where(OAuthClient.client_id.in_(idle)))
                session.add(OAuthClient(client_id=client_id, info=client_info.model_dump(mode="json"), created_at=self._clock()))
                session.commit()
                return True

        if not await asyncio.to_thread(store):
            raise RegistrationError("invalid_client_metadata", "Too many registered clients; revoke some first.")
        log.info("oauth: registered client %s (%r)", client_id, (client_info.client_name or "")[:60])

    # ---- authorize: park the request, send the browser to the consent page ----------------------------------------------
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource is not None and params.resource.rstrip("/") not in self._resources:
            raise AuthorizeError("invalid_request", f"Unknown resource {params.resource!r}: this server's MCP endpoint is {self._settings.base_url}/mcp")
        requested = [s for s in (params.scopes or ["read"]) if s in SUPPORTED_SCOPES]
        pending = Pending(client=client, params=params, requested=requested or ["read"])
        request_id = secrets.token_urlsafe(24)
        with self._lock:
            self._prune()
            while len(self._pending) >= MAX_PENDING:
                # /authorize is public: a flood must not be able to block the one real request, so the OLDEST waits no more
                self._pending.pop(next(iter(self._pending)))
            self._pending[request_id] = pending
        return f"{self._settings.oauth_consent_base}/oauth/consent?request={request_id}"

    def _issuer(self) -> str:
        """The ``iss`` returned with every authorization response (RFC 9207): byte for byte the ``issuer`` of the metadata."""
        return str(self.issuer_url)

    def pending(self, request_id: str) -> Pending | None:
        with self._lock:
            self._prune()
            return self._pending.get(request_id)

    def approve(self, request_id: str, *, user_id: str, username: str, scopes: list[str], vault_slugs: list[str]) -> str:
        """The console user said yes: mint the authorization code and return the URL to send the browser back to."""
        with self._lock:
            self._prune()
            pending = self._pending.get(request_id)
        if pending is None:
            raise ConsentError("이 요청은 만료되었거나 이미 처리되었습니다. 클라이언트(ChatGPT)에서 연결을 다시 시도하세요")
        granted = sorted({s for s in scopes if s in GRANTABLE_SCOPES and s in pending.requested})
        if not granted:
            raise ConsentError("허용할 권한 범위를 하나 이상 선택하세요 (요청된 범위 안에서만 허용됩니다)")
        known = set(self._tokens.vault_slugs())
        chosen = sorted(set(vault_slugs))
        if not chosen or not set(chosen) <= known:
            raise ConsentError("접근을 허용할 볼트를 하나 이상 선택하세요")
        with self._factory() as session:
            owner = session.get(User, user_id)
            if owner is None or not owner.is_active:
                raise ConsentError("사용자를 찾을 수 없습니다")
            if "write" in granted and owner.role != "admin":
                raise ConsentError("쓰기(write) 권한은 관리자만 허용할 수 있습니다")
        with self._lock:
            if self._pending.pop(request_id, None) is None:  # a double click: only one request gets the code
                raise ConsentError("이 요청은 이미 처리되었습니다")
            self._prune()
            if len(self._codes) >= MAX_CODES:
                raise ConsentError("처리 중인 인증이 너무 많습니다. 잠시 후 다시 시도하세요")
            code = secrets.token_urlsafe(32)
            params = pending.params
            self._codes[code] = _CodeRecord(
                code=AuthorizationCode(
                    code=code, scopes=granted, expires_at=time.time() + CODE_TTL, client_id=str(pending.client.client_id),
                    code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
                    redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly, resource=params.resource, subject=user_id,
                ),
                user_id=user_id, scopes=granted, vault_slugs=chosen,
            )
        self._audit.record(
            username, "oauth.consent_granted", target=pending.client_name,
            detail={"scopes": granted, "vaults": chosen, "redirect_host": urlsplit(str(params.redirect_uri)).hostname},
        )
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state, iss=self._issuer())

    def deny(self, request_id: str, *, username: str) -> str:
        with self._lock:
            pending = self._pending.pop(request_id, None)
        if pending is None:
            raise ConsentError("이 요청은 만료되었거나 이미 처리되었습니다")
        self._audit.record(username, "oauth.consent_denied", target=pending.client_name)
        params = pending.params
        return construct_redirect_uri(
            str(params.redirect_uri), error="access_denied", error_description="The user denied the request",
            state=params.state, iss=self._issuer(),
        )

    def _prune(self) -> None:
        now_m, now_t = time.monotonic(), time.time()
        for key in [k for k, v in self._pending.items() if now_m - v.created > PENDING_TTL]:
            del self._pending[key]
        for key in [k for k, v in self._codes.items() if v.code.expires_at < now_t]:
            del self._codes[key]

    # ---- authorization code -> tokens --------------------------------------------------------------------------------
    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str) -> AuthorizationCode | None:
        with self._lock:
            self._prune()
            record = self._codes.get(authorization_code)
            if record is None or record.code.client_id != client.client_id:
                return None
            if record.loaded:  # the code was already tried once (right or wrong): it is dead
                self._codes.pop(authorization_code, None)
                return None
            record.loaded = True
            return record.code

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode) -> OAuthToken:
        with self._lock:
            record = self._codes.pop(authorization_code.code, None)
        if record is None or record.code.client_id != client.client_id:
            raise TokenError("invalid_grant", "The authorization code is invalid or was already used.")
        name = (client.client_name or "").strip()[:60] or "client"

        def issue() -> OAuthToken:
            return self._issue(
                client_id=str(client.client_id), client_name=name, user_id=record.user_id, scopes=record.scopes,
                vault_slugs=record.vault_slugs, resource=authorization_code.resource, grant_id=None,
            )

        try:
            return await asyncio.to_thread(issue)
        except TokenServiceError as exc:
            raise TokenError("invalid_grant", str(exc)) from None

    def _issue(
        self, *, client_id: str, client_name: str, user_id: str, scopes: list[str], vault_slugs: list[str],
        resource: str | None, grant_id: str | None,
    ) -> OAuthToken:
        """Mint an access token (and create or rotate the grant's refresh token). Blocking."""
        now = self._clock()
        plain, view = self._tokens.create(
            user_id, name=f"OAuth · {client_name}", scopes=scopes, vault_slugs=vault_slugs, expires_in_days=None, expires_in=ACCESS_TTL,
        )
        refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
        with self._factory() as session:
            if grant_id is None:
                session.add(OAuthGrant(
                    client_id=client_id, user_id=user_id, scopes=scopes, vault_slugs=vault_slugs, resource=resource,
                    refresh_hash=hash_token(refresh), access_token_id=view.id, refresh_expires_at=now + REFRESH_TTL, created_at=now,
                ))
            else:
                grant = session.get(OAuthGrant, grant_id)
                if grant is None:
                    raise TokenServiceError("grant not found")
                old_token = session.get(ApiToken, grant.access_token_id) if grant.access_token_id else None
                if old_token is not None and old_token.revoked_at is None:
                    old_token.revoked_at = now  # the previous access token ends now, not at its expiry
                grant.prev_refresh_hash = grant.refresh_hash
                grant.refresh_hash = hash_token(refresh)
                grant.access_token_id = view.id
                grant.refresh_expires_at = min(now + REFRESH_TTL, grant.created_at + GRANT_MAX_AGE)
            session.commit()
        self._audit.record(f"oauth:{client_name}", "oauth.token_issued", target=view.name, detail={"scopes": scopes, "refreshed": grant_id is not None})
        return OAuthToken(
            access_token=plain, token_type="Bearer", expires_in=int(ACCESS_TTL.total_seconds()),
            scope=" ".join(scopes), refresh_token=refresh,
        )

    # ---- refresh -----------------------------------------------------------------------------------------------------
    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        def load() -> RefreshToken | None:
            digest, now = hash_token(refresh_token), self._clock()
            with self._factory() as session:
                grant = session.scalar(select(OAuthGrant).where(OAuthGrant.refresh_hash == digest))
                if grant is None:
                    replayed = session.scalar(select(OAuthGrant).where(OAuthGrant.prev_refresh_hash == digest))
                    if replayed is not None and replayed.revoked_at is None:
                        self._revoke_grant(session, replayed, now)  # a rotated-away token came back: assume it leaked
                        session.commit()
                        log.warning("oauth: a rotated refresh token was replayed; grant %s revoked", replayed.id)
                    return None
                token_row = session.get(ApiToken, grant.access_token_id) if grant.access_token_id else None
                owner = session.get(User, grant.user_id)
                # a revoked current access token (the console's "폐기") ends the grant; our own rotation revokes only the token it
                # replaces, and by then the grant points at the new one
                revoked_in_console = token_row is not None and token_row.revoked_at is not None
                if (
                    grant.client_id != client.client_id or grant.revoked_at is not None or grant.refresh_expires_at <= now
                    or owner is None or not owner.is_active or revoked_in_console
                ):
                    return None
                return RefreshToken(
                    token=refresh_token, client_id=grant.client_id, scopes=list(grant.scopes),
                    expires_at=int(grant.refresh_expires_at.timestamp()), resource=grant.resource, subject=grant.user_id,
                )

        return await asyncio.to_thread(load)

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        digest = hash_token(refresh_token.token)

        def rotate() -> OAuthToken:
            with self._factory() as session:
                grant = session.scalar(select(OAuthGrant).where(OAuthGrant.refresh_hash == digest))
                if grant is None or grant.revoked_at is not None:
                    raise TokenServiceError("The refresh token is no longer valid.")
                granted = [s for s in grant.scopes if not scopes or s in scopes]
                if not granted:
                    raise TokenServiceError("The requested scope is wider than the original grant.")
                grant_id, user_id, vaults, resource = grant.id, grant.user_id, list(grant.vault_slugs), grant.resource
            name = (client.client_name or "").strip()[:60] or "client"
            return self._issue(
                client_id=str(client.client_id), client_name=name, user_id=user_id, scopes=granted,
                vault_slugs=vaults, resource=resource, grant_id=grant_id,
            )

        try:
            return await asyncio.to_thread(rotate)
        except TokenServiceError as exc:
            raise TokenError("invalid_grant", str(exc)) from None

    # ---- access tokens: exactly the console's tokens ---------------------------------------------------------------------
    async def load_access_token(self, token: str) -> AccessToken | None:
        return await self._static.verify_token(token)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        def revoke() -> None:
            now = self._clock()
            with self._factory() as session:
                if isinstance(token, RefreshToken):
                    grant = session.scalar(select(OAuthGrant).where(OAuthGrant.refresh_hash == hash_token(token.token)))
                    if grant is not None:
                        self._revoke_grant(session, grant, now)
                else:
                    row = session.get(ApiToken, token.client_id)  # our AccessToken carries the token id, never the secret
                    if row is not None and row.revoked_at is None:
                        row.revoked_at = now
                session.commit()

        await asyncio.to_thread(revoke)

    @staticmethod
    def _revoke_grant(session: Session, grant: OAuthGrant, now: datetime) -> None:
        grant.revoked_at = now
        row = session.get(ApiToken, grant.access_token_id) if grant.access_token_id else None
        if row is not None and row.revoked_at is None:
            row.revoked_at = now
