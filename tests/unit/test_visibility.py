import pytest

from obsidian_share.vault.parser import parse_note
from obsidian_share.vault.visibility import PublishRules, evaluate, glob_match


def vis(text: str, path: str = "note.md", **rule_kwargs) -> bool:
    return evaluate(path, parse_note(text), PublishRules(**rule_kwargs)).public


def test_opt_in_default_is_private():
    assert vis("hello") is False


def test_opt_out_default_is_public():
    assert vis("hello", default_policy="opt_out") is True


@pytest.mark.parametrize("value", ["true", "True", "yes", "'true'"])
def test_frontmatter_publish_true(value):
    assert vis(f"---\npublish: {value}\n---\nx") is True


@pytest.mark.parametrize("value", ["false", "no", "'false'"])
def test_frontmatter_publish_false_beats_public_tag(value):
    assert vis(f"---\npublish: {value}\ntags: [public]\n---\n#public") is False


def test_public_tag_in_body_and_frontmatter():
    assert vis("text #public") is True
    assert vis("---\ntags: [publish]\n---\nx") is True


def test_private_tag_beats_publish_true():
    assert vis("---\npublish: true\n---\n#private") is False


def test_nested_private_tag_counts():
    assert vis("---\npublish: true\n---\n#private/health") is False


def test_exclude_glob_beats_publish_true():
    assert vis("---\npublish: true\n---\nx", path="templates/t.md", exclude_globs=("templates/**",)) is False


def test_include_glob_publishes_without_markers():
    assert vis("x", path="blog/post.md", include_globs=("blog/**",)) is True
    assert vis("x", path="other/post.md", include_globs=("blog/**",)) is False


def test_exclude_wins_over_include():
    assert vis("x", path="blog/draft/p.md", include_globs=("blog/**",), exclude_globs=("blog/draft/**",)) is False


def test_conflict_resolves_to_private_with_reason():
    result = evaluate(
        "n.md", parse_note("---\npublish: true\n---\n#draft"), PublishRules()
    )
    assert result.public is False
    assert "draft" in result.reason


def test_reason_describes_decision():
    assert "publish" in evaluate("n.md", parse_note("---\npublish: true\n---\n"), PublishRules()).reason
    assert "default" in evaluate("n.md", parse_note("x"), PublishRules()).reason


def test_custom_frontmatter_key_and_tags():
    rules = {"frontmatter_keys": ("share",), "public_tags": ("pub",), "private_tags": ("secret",)}
    assert vis("---\nshare: true\n---\n", **rules) is True
    assert vis("#pub", **rules) is True
    assert vis("#pub #secret", **rules) is False


def test_tag_matching_is_case_insensitive():
    assert vis("#Public") is True
    assert vis("#PRIVATE #public") is False


@pytest.mark.parametrize(
    "pattern,path,expected",
    [
        ("templates/**", "templates/a.md", True),
        ("templates/**", "templates/x/y.md", True),
        ("templates/**", "other/templates/a.md", False),
        ("**/private/**", "a/b/private/c.md", True),
        ("*.md", "a.md", True),
        ("*.md", "dir/a.md", False),
        ("blog/*.md", "blog/p.md", True),
        ("blog/*.md", "blog/sub/p.md", False),
        (".obsidian/**", ".obsidian/app.json", True),
    ],
)
def test_glob_match(pattern, path, expected):
    assert glob_match(pattern, path) is expected
