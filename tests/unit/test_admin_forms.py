"""Parsing and validation of admin form input (stage 5c). Everything here is untrusted."""

import pytest

from obsidian_share.admin.forms import (
    FormError,
    parse_create,
    parse_list,
    parse_rules,
    parse_sync,
    parse_theme,
)
from obsidian_share.sync.settings import SyncSettings
from obsidian_share.vault.visibility import PublishRules


def msgs(exc: pytest.ExceptionInfo[FormError]) -> str:
    return " ".join(exc.value.errors)


# --- lists -----------------------------------------------------------------------------------
def test_parse_list_splits_on_commas_and_newlines_strips_and_dedupes():
    assert parse_list("a, b\nc ,, a\n\n", limit=10, max_len=10, label="x") == ["a", "b", "c"]
    assert parse_list("  ", limit=10, max_len=10, label="x") == []


def test_parse_list_enforces_count_and_length_and_control_characters():
    with pytest.raises(FormError):
        parse_list(",".join(str(i) for i in range(11)), limit=10, max_len=10, label="태그")
    with pytest.raises(FormError):
        parse_list("x" * 11, limit=10, max_len=10, label="태그")
    with pytest.raises(FormError):
        parse_list("a\x00b", limit=10, max_len=10, label="태그")


# --- rules ---------------------------------------------------------------------------------------
def rules_form(**kw):
    base = {
        "default_policy": "opt_in", "frontmatter_keys": "publish", "public_tags": "public, publish",
        "private_tags": "private, draft", "include_globs": "", "exclude_globs": ".obsidian/**\ntemplates/**",
    }
    return {**base, **kw}


CURRENT = PublishRules()


def test_valid_rules_roundtrip():
    rules = parse_rules(rules_form(include_globs="blog/**\nnotes/*.md", public_tags="#shared, public"), current=CURRENT, is_admin=True)
    assert rules.default_policy == "opt_in" and rules.include_globs == ("blog/**", "notes/*.md")
    assert rules.public_tags == ("shared", "public"), "a leading # is stripped"
    assert rules.exclude_globs == (".obsidian/**", "templates/**") and rules.frontmatter_keys == ("publish",)


@pytest.mark.parametrize(
    "field,value",
    [
        ("default_policy", "everything"), ("frontmatter_keys", ""), ("frontmatter_keys", "bad key!"),
        ("public_tags", "has space"), ("public_tags", "x" * 51), ("private_tags", "<script>"),
        ("include_globs", "/etc/**"), ("include_globs", "../secrets/**"), ("exclude_globs", "a/../b"),
        ("include_globs", "x" * 201), ("include_globs", "\n".join(f"d{i}/**" for i in range(51))),
    ],
)
def test_bad_rule_input_is_rejected(field, value):
    with pytest.raises(FormError):
        parse_rules(rules_form(**{field: value}), current=CURRENT, is_admin=True)


def test_opt_out_needs_admin_and_explicit_confirmation():
    form = rules_form(default_policy="opt_out")
    with pytest.raises(FormError) as e1:
        parse_rules(form, current=CURRENT, is_admin=False)
    assert "관리자" in msgs(e1)
    with pytest.raises(FormError) as e2:
        parse_rules(form, current=CURRENT, is_admin=True)
    assert "확인" in msgs(e2)
    assert parse_rules({**form, "confirm_opt_out": "on"}, current=CURRENT, is_admin=True).default_policy == "opt_out"


def test_keeping_an_existing_opt_out_policy_needs_no_new_confirmation_or_privileges():
    already = PublishRules(default_policy="opt_out")
    assert parse_rules(rules_form(default_policy="opt_out"), current=already, is_admin=False).default_policy == "opt_out"


def test_all_errors_are_reported_together():
    with pytest.raises(FormError) as info:
        parse_rules(rules_form(default_policy="x", frontmatter_keys="", public_tags="a b"), current=CURRENT, is_admin=True)
    assert len(info.value.errors) >= 3


# --- sync ---------------------------------------------------------------------------------------------
def sync_form(**kw):
    base = {
        "pull_interval": "60", "push_debounce": "5", "auto_push": "on", "sync_owner": "server",
        "max_push_attempts": "3", "retry_backoff": "2", "max_delete_ratio": "0.5", "min_files_for_delete_guard": "10",
    }
    return {**base, **kw}


def test_valid_sync_settings():
    s = parse_sync(sync_form(pull_interval="120", auto_push="", sync_owner="external"), current=SyncSettings(), is_admin=True)
    assert s == SyncSettings(pull_interval=120.0, push_debounce=5.0, auto_push=False, sync_owner="external")


@pytest.mark.parametrize(
    "field,value",
    [
        ("pull_interval", "1"), ("pull_interval", "100000"), ("pull_interval", "nan"), ("pull_interval", "inf"), ("pull_interval", "abc"),
        ("push_debounce", "-1"), ("push_debounce", "999"), ("sync_owner", "nobody"), ("max_push_attempts", "0"),
        ("max_push_attempts", "11"), ("max_push_attempts", "2.5"), ("retry_backoff", "0"), ("retry_backoff", "61"),
        ("max_delete_ratio", "0"), ("max_delete_ratio", "1.5"), ("min_files_for_delete_guard", "0"), ("pull_interval", ""),
    ],
)
def test_bad_sync_input_is_rejected(field, value):
    with pytest.raises(FormError):
        parse_sync(sync_form(**{field: value}), current=SyncSettings(), is_admin=True)


# --- theme ---------------------------------------------------------------------------------------------
def theme_form(**kw):
    base = {"site_title": "My Vault", "preset": "nord", "accent_color": "#ff8800", "default_mode": "dark", "footer_text": "© me", "logo_url": ""}
    return {**base, **kw}


def test_valid_theme_and_multi_vault_flag():
    t = parse_theme(theme_form(multi_vault="on"), allow_multi_vault=True)
    assert (t.site_title, t.preset, t.accent_color, t.default_mode, t.multi_vault) == ("My Vault", "nord", "#ff8800", "dark", True)
    assert parse_theme(theme_form(multi_vault="on"), allow_multi_vault=False).multi_vault is None, "operators cannot change it"
    assert parse_theme(theme_form(logo_url="/static/logo.png"), allow_multi_vault=False).logo_url == "/static/logo.png"
    assert parse_theme(theme_form(logo_url="https://cdn.example.com/l.png"), allow_multi_vault=False).logo_url.startswith("https://")


@pytest.mark.parametrize(
    "field,value",
    [
        ("site_title", ""), ("site_title", "x" * 101), ("site_title", "a\x00b"), ("preset", "../../x"), ("preset", "neon"),
        ("accent_color", "red;}</style><script>"), ("accent_color", "#12345"), ("accent_color", "#ggg000"), ("accent_color", "#ff0000\n"),
        ("default_mode", "auto"), ("footer_text", "x" * 301), ("logo_url", "javascript:alert(1)"),
        ("logo_url", "//evil.example/x.png"), ("logo_url", "http://insecure.example/x.png"), ("logo_url", "data:image/png;base64,AA"),
    ],
)
def test_bad_theme_input_is_rejected(field, value):
    with pytest.raises(FormError):
        parse_theme(theme_form(**{field: value}), allow_multi_vault=True)


# --- vault creation ------------------------------------------------------------------------------------------
def create_form(**kw):
    base = {"slug": "main", "name": "Main", "source_type": "local", "local_path": "/vaults/main", "git_url": "", "branch": "main"}
    return {**base, **kw}


def test_valid_create_local_and_clone():
    local = parse_create(create_form())
    assert (local.slug, local.source_type, str(local.local_path), local.git_url) == ("main", "local", "/vaults/main", None)
    clone = parse_create(create_form(source_type="clone", local_path="", git_url="https://github.com/x/y.git", credential=" ghp_tok ", is_default="on"))
    assert clone.git_url == "https://github.com/x/y.git" and clone.credential == "ghp_tok" and clone.is_default is True and clone.local_path is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"slug": "../x"}, {"slug": "admin"}, {"slug": ""}, {"name": ""}, {"name": "x" * 101}, {"source_type": "ftp"},
        {"local_path": ""}, {"local_path": "relative/path"}, {"local_path": "/a\x00b"}, {"branch": "-bad"}, {"branch": "a..b"},
        {"source_type": "clone", "git_url": "", "local_path": ""}, {"source_type": "clone", "git_url": "file:///etc", "local_path": ""},
        {"source_type": "clone", "git_url": "-oProxyCommand=x", "local_path": ""}, {"git_url": "https://user:pw@github.com/x/y.git"},
    ],
)
def test_bad_create_input_is_rejected(overrides):
    with pytest.raises(FormError):
        parse_create(create_form(**overrides))
