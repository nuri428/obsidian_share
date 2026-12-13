"""Encryption of stored git credentials.

The Fernet key is DERIVED from ``SECRET_KEY`` with HKDF and a purpose label, so the raw secret
(which other components may use for signing) is never used directly as an encryption key.
``MultiFernet`` makes key rotation possible: encrypt with the newest key, decrypt with any.
"""

from __future__ import annotations

import base64
from collections.abc import Sequence

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_SALT = b"obsidian-share/v1"
VAULT_CREDENTIALS = b"vault-credentials"


class SecretBoxError(Exception):
    """Decryption failed (wrong key, corrupted or foreign data)."""


def derive_fernet_key(secret: str, *, info: bytes = VAULT_CREDENTIALS) -> bytes:
    raw = HKDF(algorithm=hashes.SHA256(), length=32, salt=_SALT, info=info).derive(secret.encode("utf-8"))
    return base64.urlsafe_b64encode(raw)


class SecretBox:
    def __init__(self, secret_key: str, previous: Sequence[str] = ()) -> None:
        keys = [secret_key, *previous]
        self._fernet = MultiFernet([Fernet(derive_fernet_key(key)) for key in keys])

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, token: str) -> str:
        try:
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, UnicodeError):
            raise SecretBoxError("stored credential could not be decrypted") from None
