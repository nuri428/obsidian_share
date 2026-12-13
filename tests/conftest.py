"""Shared fixtures."""

import pytest
from argon2 import PasswordHasher

from obsidian_share.core import security


@pytest.fixture(autouse=True)
def cheap_password_hasher():
    """argon2 with production parameters costs ~50 ms per hash; the suite hashes hundreds of
    passwords. Parameters stay realistic in kind (argon2id, salted), just small."""
    security.set_hasher(PasswordHasher(time_cost=2, memory_cost=1024, parallelism=1))
    yield
    security.set_hasher(PasswordHasher())
