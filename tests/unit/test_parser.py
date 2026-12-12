from obsidian_share.vault.parser import parse_note


def test_frontmatter_and_body_split():
    note = parse_note("---\ntitle: Hello\npublish: true\n---\n# Body\ntext")
    assert note.frontmatter["title"] == "Hello"
    assert note.frontmatter["publish"] is True
    assert note.body.startswith("# Body")


def test_invalid_frontmatter_does_not_raise():
    note = parse_note("---\n: : bad: [yaml\n---\nbody")
    assert note.frontmatter == {}
    assert "body" in note.body


def test_wikilink_variants():
    note = parse_note("[[A]] [[B|alias]] [[C#Heading]] [[D#H|x]]")
    got = [(l.target, l.alias, l.heading, l.embed) for l in note.links]
    assert got == [
        ("A", None, None, False),
        ("B", "alias", None, False),
        ("C", None, "Heading", False),
        ("D", "x", "H", False),
    ]


def test_embed_links_flagged():
    note = parse_note("![[pic.png]] ![[Other note]]")
    assert [(l.target, l.embed) for l in note.links] == [("pic.png", True), ("Other note", True)]


def test_links_in_code_are_ignored():
    text = "real [[A]]\n```\n[[fenced]]\n```\ninline `[[code]]` end"
    assert [l.target for l in parse_note(text).links] == ["A"]


def test_inline_tags_and_nested_tags():
    note = parse_note("hello #public and #area/work/deep ok")
    assert note.tags == {"public", "area/work/deep", "area/work", "area"}


def test_tags_ignore_headings_urls_and_code():
    text = "# Heading\nsee http://x.com/#anchor and `#code`\n```\n#fenced\n```"
    assert parse_note(text).tags == set()


def test_frontmatter_tags_list_and_string():
    assert parse_note("---\ntags: [a, b]\n---\n").tags == {"a", "b"}
    assert parse_note("---\ntags: a, b\n---\n").tags == {"a", "b"}
    assert parse_note("---\ntags:\n  - '#x'\n---\n").tags == {"x"}


def test_title_prefers_frontmatter_then_h1_then_fallback():
    assert parse_note("---\ntitle: T\n---\n# H").title("f") == "T"
    assert parse_note("# H1\ntext").title("f") == "H1"
    assert parse_note("text").title("fallback") == "fallback"


def test_aliases_from_frontmatter():
    assert parse_note("---\naliases: [Foo, Bar]\n---\n").aliases == ("Foo", "Bar")
    assert parse_note("---\naliases: Foo\n---\n").aliases == ("Foo",)


def test_indented_fence_hides_tags_and_links():
    text = "- item\n  ```\n  #public [[hidden]]\n  ```\nafter [[real]]"
    note = parse_note(text)
    assert "public" not in note.tags
    assert [l.target for l in note.links] == ["real"]


def test_longer_fence_is_not_closed_by_shorter_one():
    text = "````\n```\n#public\n```\n````\n#after"
    note = parse_note(text)
    assert note.tags == {"after"}


def test_unclosed_fence_hides_rest_of_document():
    assert parse_note("```\n#public [[x]]\nmore").tags == set()


def test_tilde_fence_and_info_string_closer_rules():
    assert parse_note("~~~\n#a\n~~~\n#b").tags == {"b"}
    assert parse_note("```\n#a\n```python\n#c\n```\n#b").tags == {"b"}


def test_digit_only_hash_is_not_a_tag_but_mixed_is():
    assert parse_note("issue #123 and #2024-plan").tags == {"2024-plan"}
