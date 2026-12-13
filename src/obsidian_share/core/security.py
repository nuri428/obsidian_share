"""Password hashing, password policy, session ids and API tokens.

Only HASHES of session ids and API tokens are ever stored: a copy of the database is not enough
to impersonate anyone. Passwords use argon2id.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 200
MIN_DISTINCT_CHARS = 4
API_TOKEN_PREFIX = "osk_"
_COMMON = frozenset({
    "password1234", "password12345", "passw0rd1234", "qwertyuiop12", "qwerty123456", "letmein12345",
    "iloveyou1234", "administrator", "welcome12345", "obsidianshare",
})

_hasher = PasswordHasher()
_dummy_hash: str | None = None


class PasswordPolicyError(ValueError):
    """The password is too weak; the message is safe to show to the user."""


def set_hasher(hasher: PasswordHasher) -> None:
    """Swap the argon2 parameters (tests use cheap ones; production keeps the defaults)."""
    global _hasher, _dummy_hash
    _hasher, _dummy_hash = hasher, None


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(hashed: str | None, password: str) -> bool:
    """True only for a matching hash; garbage hashes and mismatches are both just ``False``."""
    if not isinstance(hashed, str) or not hashed:
        return False
    try:
        return _hasher.verify(hashed, password)
    except (VerificationError, InvalidHashError, ValueError):
        return False


def needs_rehash(hashed: str) -> bool:
    try:
        return _hasher.check_needs_rehash(hashed)
    except (InvalidHashError, ValueError):
        return True


def dummy_verify(password: str) -> bool:
    """Spend the same time as a real check, for logins naming a user that does not exist, so
    response time does not reveal which usernames are real."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = _hasher.hash(secrets.token_urlsafe(16))
    verify_password(_dummy_hash, password)
    return False


def validate_password(password: str, *, username: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"the password must be at least {MIN_PASSWORD_LENGTH} characters")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"the password must be at most {MAX_PASSWORD_LENGTH} characters")
    lowered = password.casefold()
    if lowered == username.casefold() or lowered in _COMMON:
        raise PasswordPolicyError("that password is too easy to guess")
    if password.isdigit() or len(set(password)) < MIN_DISTINCT_CHARS:
        raise PasswordPolicyError("use a longer, less repetitive password or a passphrase")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_session_id() -> str:
    return secrets.token_urlsafe(32)


def generate_api_token() -> tuple[str, str, str]:
    """Return ``(plaintext, display_prefix, sha256_hex)``. The plaintext is shown to the admin
    once; only the prefix (for recognising it in a list) and the hash are stored."""
    plain = API_TOKEN_PREFIX + secrets.token_urlsafe(32)
    return plain, plain[:8], hash_token(plain)


def constant_time_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
