"""The token an administrator types in the console, stored together with the host it was typed for.

The host travels INSIDE the encrypted value, so a token cannot be separated from it by editing another column, and no
migration is needed. A value without the marker (written before the host was recorded) has no host: it is released
only while the vault's source stays as it is (see ``VaultAdmin.update_source``).
"""

from __future__ import annotations

_MARK = "obsidian-share-credential-v1"


def seal(host: str | None, token: str) -> str:
    return f"{_MARK}\n{(host or '').lower()}\n{token}"


def unseal(stored: str) -> tuple[str | None, str]:
    """-> (host the token was typed for, or None when unknown; the token)"""
    mark, separator, rest = stored.partition("\n")
    if mark != _MARK or not separator:
        return None, stored
    host, _, token = rest.partition("\n")
    return (host or None), token
