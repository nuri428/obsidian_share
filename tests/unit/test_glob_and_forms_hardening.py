"""Stage 9 review: glob matching must be linear-ish and keep its exact meaning; form parsing must be linear;
non-administrators must not be able to widen what is published or switch off the delete guard."""

import random
import re
import time

import pytest

from obsidian_share.admin.forms import FormError, parse_list, parse_rules, parse_sync
from obsidian_share.sync.settings import SyncSettings
from obsidian_share.vault.visibility import PublishRules, glob_match


def timed(fn):
    started = time.perf_counter()
    result = fn()
    return result, time.perf_counter() - started


# ---- the OLD regex translation is the oracle for meaning -------------------------------------------------------
def oracle(pattern: str, path: str) -> bool:
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.fullmatch("".join(out), path) is not None


def test_glob_meaning_is_unchanged_on_thousands_of_random_cases():
    rng = random.Random(20260213)
    pattern_atoms = ["a", "b", "/", "*", "**", "**/", "?", ".", "ab"]
    path_atoms = ["a", "b", "/", ".", "ab", "ba"]
    checked = 0
    for _ in range(6000):
        pattern = "".join(rng.choice(pattern_atoms) for _ in range(rng.randint(1, 7)))
        path = "".join(rng.choice(path_atoms) for _ in range(rng.randint(0, 9)))
        assert glob_match(pattern, path) == oracle(pattern, path), (pattern, path)
        checked += 1
    assert checked == 6000


@pytest.mark.parametrize(
    "pattern,path,expected",
    [
        ("templates/**", "templates/a/b.md", True), ("templates/**", "templates", False),
        ("**/x.md", "x.md", True), ("**/x.md", "a/b/x.md", True), ("**/x.md", "a/bx.md", False),
        ("*.md", "a.md", True), ("*.md", "d/a.md", False), ("d/*/n.md", "d/e/n.md", True),
        ("blog/**", "blog/2026/post.md", True), ("a?c.md", "abc.md", True), ("a?c.md", "a/c.md", False),
        (".obsidian/**", ".obsidian/app.json", True), ("**", "anything/at/all.md", True),
    ],
)
def test_well_known_patterns(pattern, path, expected):
    assert glob_match(pattern, path) is expected


# ---- cost -----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "pattern,path",
    [
        ("*a*a*a*a*x", "a" * 240 + ".md"),
        ("*a*a*a*a*a*a*a*a*x", "a" * 1500),
        ("**/**/**/**/x", "a/" * 250 + "b.md"),
        ("**/a/**/a/**/x", "a/" * 500 + "b.md"),
        ("*" * 150 + "y", "x" * 1500),
    ],
)
def test_pathological_globs_are_cheap(pattern, path):
    result, took = timed(lambda: glob_match(pattern, path))
    assert result is False and took < 0.5, f"{took:.2f}s"


def test_absurdly_long_paths_never_match_instead_of_burning_cpu():
    _, took = timed(lambda: glob_match("**/x", "a/" * 50_000))
    assert took < 0.2


# ---- parse_list ---------------------------------------------------------------------------------------------------------
def test_parse_list_is_linear_on_huge_inputs():
    with pytest.raises(FormError):
        timed(lambda: parse_list(",".join(map(str, range(200_000))), limit=50, max_len=200, label="x"))
    _, took = timed(lambda: pytest.raises(FormError, parse_list, ",".join(map(str, range(40_000))), limit=50, max_len=200, label="x"))
    assert took < 0.5, f"{took:.1f}s"


def test_parse_list_still_dedupes_and_orders():
    assert parse_list("b, a,\nb ,c,a", limit=10, max_len=5, label="x") == ["b", "a", "c"]
    assert parse_list("B,b", limit=10, max_len=5, label="x", lower=True) == ["b"]


# ---- operators cannot widen publication ------------------------------------------------------------------------------------
CURRENT = PublishRules(
    default_policy="opt_in", frontmatter_keys=("publish",), public_tags=("public",),
    private_tags=("private", "draft"), include_globs=("blog/**",), exclude_globs=(".obsidian/**", "templates/**"),
)


def form_for(rules: PublishRules, **override: str) -> dict[str, str]:
    base = {
        "default_policy": rules.default_policy, "frontmatter_keys": ", ".join(rules.frontmatter_keys),
        "public_tags": ", ".join(rules.public_tags), "private_tags": ", ".join(rules.private_tags),
        "include_globs": "\n".join(rules.include_globs), "exclude_globs": "\n".join(rules.exclude_globs),
    }
    return {**base, **override}


@pytest.mark.parametrize(
    "override",
    [
        {"include_globs": "blog/**\n**"},                     # publish everything
        {"include_globs": "blog/**\nnotes/**"},               # any new include
        {"public_tags": "public, share"},                      # a new public tag
        {"private_tags": "private"},                           # a private tag removed
        {"exclude_globs": ".obsidian/**"},                     # an exclusion removed
        {"frontmatter_keys": "publish, share"},                # more keys
        {"frontmatter_keys": "visible"},                       # different key: old vetoes stop applying
    ],
)
def test_an_operator_cannot_widen_what_is_published(override):
    with pytest.raises(FormError) as refused:
        parse_rules(form_for(CURRENT, **override), current=CURRENT, is_admin=False)
    assert "관리자" in " ".join(refused.value.errors)
    widened = parse_rules(form_for(CURRENT, **override), current=CURRENT, is_admin=True)
    assert widened != CURRENT, "an administrator may make the same change"


def test_an_operator_can_make_the_rules_stricter_or_leave_them_alone():
    assert parse_rules(form_for(CURRENT), current=CURRENT, is_admin=False) == CURRENT
    stricter = parse_rules(
        form_for(CURRENT, include_globs="", private_tags="private, draft, wip", exclude_globs=".obsidian/**\ntemplates/**\ndrafts/**"),
        current=CURRENT, is_admin=False,
    )
    assert stricter.include_globs == () and "wip" in stricter.private_tags and "drafts/**" in stricter.exclude_globs


def test_opt_out_is_still_admin_only_and_needs_confirmation():
    with pytest.raises(FormError):
        parse_rules(form_for(CURRENT, default_policy="opt_out"), current=CURRENT, is_admin=False)
    with pytest.raises(FormError):
        parse_rules(form_for(CURRENT, default_policy="opt_out"), current=CURRENT, is_admin=True)
    ok = parse_rules(form_for(CURRENT, default_policy="opt_out", confirm_opt_out="on"), current=CURRENT, is_admin=True)
    assert ok.default_policy == "opt_out"


# ---- the delete guard ---------------------------------------------------------------------------------------------------------
SYNC_FORM = {
    "pull_interval": "60", "push_debounce": "5", "auto_push": "on", "sync_owner": "server",
    "max_push_attempts": "3", "retry_backoff": "2", "max_delete_ratio": "0.5", "min_files_for_delete_guard": "10",
}
CURRENT_SYNC = SyncSettings(max_delete_ratio=0.5, min_files_for_delete_guard=10)


def test_an_operator_cannot_switch_off_the_mass_delete_guard():
    for field, value in [("max_delete_ratio", "1"), ("min_files_for_delete_guard", "10000")]:
        with pytest.raises(FormError) as refused:
            parse_sync({**SYNC_FORM, field: value}, current=CURRENT_SYNC, is_admin=False)
        assert "관리자" in " ".join(refused.value.errors)
        changed = parse_sync({**SYNC_FORM, field: value}, current=CURRENT_SYNC, is_admin=True)
        assert getattr(changed, field) == float(value) or getattr(changed, field) == int(float(value))


def test_an_operator_can_still_change_the_ordinary_sync_settings():
    result = parse_sync({**SYNC_FORM, "pull_interval": "120", "push_debounce": "9"}, current=CURRENT_SYNC, is_admin=False)
    assert result.pull_interval == 120 and result.push_debounce == 9
    assert result.max_delete_ratio == CURRENT_SYNC.max_delete_ratio
