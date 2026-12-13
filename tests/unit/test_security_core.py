"""Settings, password hashing, token helpers and the credential box (stage 5a)."""

import hashlib

import pytest

from obsidian_share.core.config import AppSettings
from obsidian_share.core.crypto import SecretBox, SecretBoxError
from obsidian_share.core.security import (
    PasswordPolicyError,
    constant_time_equal,
    dummy_verify,
    generate_api_token,
    generate_session_id,
    hash_password,
    hash_token,
    needs_rehash,
    validate_password,
    verify_password,
)

GOOD_KEY = "Zq8vN2mXk4Rj7TcYw1BhLp9DsGf3AeUo5VtKiHn6"


# --- settings -----------------------------------------------------------------------------
def make(**kw) -> AppSettings:
    return AppSettings(_env_file=None, **{"secret_key": GOOD_KEY, **kw})


def test_settings_defaults_and_derived_flags(tmp_path):
    s = make(data_dir=tmp_path)
    assert s.base_url == "http://localhost:8000" and s.cookie_secure is False
    assert s.session_cookie_name == "session"
    secure = make(base_url="https://vault.example.com", data_dir=tmp_path)
    assert secure.cookie_secure is True and secure.session_cookie_name == "__Host-session"
    assert secure.db_url == f"sqlite:///{tmp_path / 'app.db'}"


@pytest.mark.parametrize("bad", ["", "short", "x" * 31, "change-me-" + "x" * 30, "CHANGEME" * 6, "secret" * 8, "password" * 5, "a" * 40])
def test_weak_or_placeholder_secret_keys_are_rejected(bad):
    with pytest.raises(ValueError):
        make(secret_key=bad)


def test_secret_key_is_never_shown_in_repr():
    assert GOOD_KEY not in repr(make()) and GOOD_KEY not in str(make())


def test_secret_key_is_required():
    with pytest.raises(ValueError):
        AppSettings(_env_file=None)


@pytest.mark.parametrize("url", ["ftp://x", "vault.example.com", "javascript:alert(1)", "https://", "http://exa mple.com"])
def test_base_url_must_be_http_or_https(url):
    with pytest.raises(ValueError):
        make(base_url=url)


def test_base_url_trailing_slash_is_normalised():
    assert make(base_url="https://vault.example.com/").base_url == "https://vault.example.com"


def test_setup_token_is_optional_and_secret(tmp_path):
    assert make().setup_token is None
    s = make(setup_token="a-long-random-setup-token")
    assert "a-long-random-setup-token" not in repr(s)
    assert s.setup_token.get_secret_value() == "a-long-random-setup-token"


def test_settings_read_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("SECRET_KEY", GOOD_KEY)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("BASE_URL", "https://example.org")
    s = AppSettings(_env_file=None)
    assert s.data_dir == tmp_path and s.cookie_secure


# --- passwords ----------------------------------------------------------------------------
def test_hash_and_verify_roundtrip():
    hashed = hash_password("correct horse battery staple")
    assert hashed.startswith("$argon2id$") and "correct horse" not in hashed
    assert verify_password(hashed, "correct horse battery staple") is True
    assert verify_password(hashed, "wrong password entirely") is False


def test_hashes_are_salted():
    assert hash_password("same password 123") != hash_password("same password 123")


@pytest.mark.parametrize("garbage", ["", "not-a-hash", "$argon2id$broken", None])
def test_verify_never_raises_on_garbage_hashes(garbage):
    assert verify_password(garbage, "whatever password") is False


def test_dummy_verify_costs_like_a_real_check():
    import time

    started = time.perf_counter()
    dummy_verify("some attempted password")
    assert time.perf_counter() - started > 0.001  # it really runs argon2


def test_needs_rehash_flags_outdated_parameters():
    from argon2 import PasswordHasher

    weak = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash("a password 12345")
    assert needs_rehash(weak) is True
    assert needs_rehash(hash_password("a password 12345")) is False


@pytest.mark.parametrize(
    "password,username",
    [("short", "nuri"), ("a" * 11, "nuri"), ("nuri-the-admin", "nuri-the-admin"), ("NURI-THE-ADMIN", "nuri-the-admin"), ("password1234", "x"), ("123456789012", "x"), ("a" * 300, "x")],
)
def test_password_policy_rejects_weak_passwords(password, username):
    with pytest.raises(PasswordPolicyError):
        validate_password(password, username=username)


def test_password_policy_accepts_passphrases():
    validate_password("correct horse battery staple", username="nuri")
    validate_password("한글로 된 아주 긴 암호문 입니다", username="nuri")


# --- tokens and ids -------------------------------------------------------------------------
def test_session_ids_are_long_random_and_only_their_hash_is_stored():
    a, b = generate_session_id(), generate_session_id()
    assert a != b and len(a) >= 43
    assert hash_token(a) == hashlib.sha256(a.encode()).hexdigest() and hash_token(a) != a


def test_api_tokens_have_a_prefix_a_display_prefix_and_a_hash():
    plain, display, digest = generate_api_token()
    assert plain.startswith("osk_") and len(plain) >= 40
    assert display == plain[:8] and plain not in display + digest
    assert digest == hash_token(plain)
    assert generate_api_token()[0] != plain


def test_constant_time_equal():
    assert constant_time_equal("abc", "abc") and not constant_time_equal("abc", "abd")
    assert not constant_time_equal("abc", "") and not constant_time_equal("", "abc")
    assert constant_time_equal("한글", "한글")


# --- credential box ---------------------------------------------------------------------------
def test_secret_box_roundtrip_and_ciphertext_hides_the_plaintext():
    box = SecretBox(GOOD_KEY)
    token = box.encrypt("ghp_supersecret")
    assert "ghp_supersecret" not in token and box.decrypt(token) == "ghp_supersecret"
    assert box.encrypt("ghp_supersecret") != token  # fresh IV each time


def test_secret_box_with_the_wrong_key_fails_cleanly():
    token = SecretBox(GOOD_KEY).encrypt("value")
    with pytest.raises(SecretBoxError):
        SecretBox("z" * 40 + "!").decrypt(token)
    with pytest.raises(SecretBoxError):
        SecretBox(GOOD_KEY).decrypt("not-a-fernet-token")


def test_secret_box_supports_key_rotation():
    old_box = SecretBox("old-key-" + "o" * 40)
    token = old_box.encrypt("rotating")
    rotated = SecretBox("new-key-" + "n" * 40, previous=["old-key-" + "o" * 40])
    assert rotated.decrypt(token) == "rotating"
    assert rotated.decrypt(rotated.encrypt("fresh")) == "fresh"
    with pytest.raises(SecretBoxError):
        SecretBox("new-key-" + "n" * 40).decrypt(token)


def test_derived_keys_are_labelled_and_deterministic():
    from obsidian_share.core.crypto import derive_fernet_key

    first = derive_fernet_key(GOOD_KEY, info=b"vault-credentials")
    assert first == derive_fernet_key(GOOD_KEY, info=b"vault-credentials")
    assert first != derive_fernet_key(GOOD_KEY, info=b"something-else")
    assert first != derive_fernet_key(GOOD_KEY + "x", info=b"vault-credentials")
    assert GOOD_KEY.encode() not in first
