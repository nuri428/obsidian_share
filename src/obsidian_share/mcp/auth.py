"""Bearer-token authentication for the MCP endpoint.

Every request is verified against the database (no cache): revoking a token, deactivating its
owner, expiry and a shrinking vault range therefore take effect on the very next call. The
plaintext token never leaves this function; what the tools see is the token id and its claims.
"""

from __future__ import annotations

import asyncio

from fastmcp.server.auth import AccessToken, AuthProvider

from obsidian_share.admin.tokens import TokenInfo, TokenService


class TokenAuth(AuthProvider):
    def __init__(self, tokens: TokenService) -> None:
        super().__init__()
        self._tokens = tokens

    async def verify_token(self, token: str) -> AccessToken | None:
        info = await asyncio.to_thread(self._tokens.verify, token)
        if info is None:
            return None
        return AccessToken(
            token=info.token_id,  # an id, never the secret
            client_id=info.token_id,
            scopes=sorted(info.scopes),
            claims={
                "name": info.name, "prefix": info.prefix, "owner_id": info.owner_id,
                "owner": info.owner, "vaults": sorted(info.vault_slugs),
            },
        )


def token_info_from(access: AccessToken) -> TokenInfo:
    claims = access.claims
    return TokenInfo(
        token_id=access.client_id, name=str(claims.get("name", "token")), prefix=str(claims.get("prefix", "")),
        owner_id=str(claims.get("owner_id", "")), owner=str(claims.get("owner", "")),
        scopes=frozenset(access.scopes), vault_slugs=frozenset(claims.get("vaults", ())),
    )
