"""The public home page of an LLM wiki: the wiki index plus recent updates (stage 12, step 4)."""

import os

import pytest

from tests.integration.test_admin_vaults import Console

WIKI = {"kind": "llm_wiki", "wiki_dir": "wiki", "private_tags": "private, internal"}


def make_wiki(con: Console, files: dict[str, str], mtimes: dict[str, float] | None = None, **form):
    path = con.make_vault_dir("kb", files)
    for rel, stamp in (mtimes or {}).items():
        os.utime(path / rel, (stamp, stamp))
    assert con.create("kb", path=path, **{**WIKI, **form}).status_code == 303
    return path


FILES = {
    "wiki/index.md": "# Welcome\nThis is the wiki introduction. See [the concept](concepts/alpha.md).\n",
    "wiki/concepts/alpha.md": "# Alpha concept\nbody\n",
    "wiki/concepts/beta.md": "# Beta concept\nbody\n",
    "wiki/hidden.md": "---\ntags: [internal]\n---\n# Hidden by its tag\n",
    "notes/mine.md": "# My private note\n",
}
STAMPS = {"wiki/concepts/alpha.md": 1_700_000_000, "wiki/concepts/beta.md": 1_800_000_000, "wiki/index.md": 1_900_000_000, "wiki/hidden.md": 1_950_000_000, "notes/mine.md": 1_990_000_000}


@pytest.fixture
def con(tmp_path) -> Console:
    return Console(tmp_path)


def test_the_home_page_shows_the_wiki_index_and_the_newest_public_pages_first(con):
    make_wiki(con, FILES, STAMPS)
    page = con.client().get("/").text
    assert "This is the wiki introduction." in page and 'href="/n/wiki/concepts/alpha"' in page
    recent = page.split("최근 업데이트")[1]
    assert recent.index("Beta concept") < recent.index("Alpha concept"), "newest first"
    assert "2027-01-15" in recent and "2023-11-14" in recent, "each entry shows its date"


def test_nothing_private_leaks_into_the_recent_list(con):
    make_wiki(con, FILES, STAMPS)
    page = con.client().get("/").text
    for private_title in ("Hidden by its tag", "My private note"):
        assert private_title not in page
    assert "/n/notes/mine" not in page and "/n/wiki/hidden" not in page


def test_the_landing_page_itself_is_not_repeated_in_the_recent_list(con):
    make_wiki(con, FILES, STAMPS)
    recent = con.client().get("/").text.split("최근 업데이트")[1]
    assert "/n/wiki/index" not in recent


def test_a_landing_page_that_is_private_is_not_shown_and_the_site_still_works(con):
    files = {**FILES, "wiki/index.md": "---\ntags: [private]\n---\n# Welcome\nSECRET INTRODUCTION\n"}
    make_wiki(con, files, STAMPS)
    response = con.client().get("/")
    assert response.status_code == 200 and "SECRET INTRODUCTION" not in response.text
    assert "Alpha concept" in response.text, "the recent list still works"


def test_a_wiki_without_an_index_page_renders_the_normal_home_page(con):
    make_wiki(con, {k: v for k, v in FILES.items() if k != "wiki/index.md"}, {k: v for k, v in STAMPS.items() if k != "wiki/index.md"})
    page = con.client().get("/")
    assert page.status_code == 200 and "Alpha concept" in page.text and 'id="graph"' in page.text


def test_the_graph_is_still_on_the_home_page_and_markup_in_the_index_is_escaped(con):
    files = {**FILES, "wiki/index.md": "# Welcome\n<script>alert(1)</script> and <img src=x onerror=alert(2)>\n"}
    make_wiki(con, files, STAMPS)
    page = con.client().get("/").text
    assert 'id="graph"' in page and "<script>alert(1)</script>" not in page and "<img src=x" not in page


def test_an_obsidian_vault_keeps_its_plain_home_page(con):
    path = con.make_vault_dir("main", {"Home.md": "---\npublish: true\n---\n# Home\n", "wiki/index.md": "---\npublish: true\n---\n# Not a landing page\nwiki-intro-marker\n"})
    assert con.create("main", path=path).status_code == 303
    page = con.client().get("/").text
    assert "최근 업데이트" not in page and "wiki-intro-marker" not in page
    assert 'id="graph"' in page


def test_a_page_made_private_after_the_fact_disappears_from_the_home_page_at_once(con):
    path = make_wiki(con, FILES, STAMPS)
    assert "Beta concept" in con.client().get("/").text
    (path / "wiki/concepts/beta.md").write_text("---\ntags: [private]\n---\n# Beta concept\n", encoding="utf-8")
    con.registry.get("kb").index.update_files(["wiki/concepts/beta.md"])
    assert "Beta concept" not in con.client().get("/").text


def test_the_landing_page_is_rendered_with_the_public_view_and_is_never_stale(con):
    files = {**FILES, "wiki/index.md": "# Welcome\nSee [p](../notes/mine.md) and [[My private note]] and [h](hidden.md)\n"}
    path = make_wiki(con, files, STAMPS)
    page = con.client().get("/").text
    intro = page.split('class="prose landing"')[1].split("</article>")[0]
    assert "notes/mine" not in intro and "/n/wiki/hidden" not in intro, "no path or link to a private page"
    assert intro.count('class="wikilink broken"') == 3, "private targets render as plain text, exactly like a missing one"
    (path / "wiki/index.md").write_text("# Welcome\nSECOND VERSION\n", encoding="utf-8")
    con.registry.get("kb").index.update_files(["wiki/index.md"])
    fresh = con.client().get("/").text.split('class="prose landing"')[1].split("</article>")[0]
    assert "SECOND VERSION" in fresh and "wikilink" not in fresh, "the edited index replaces the cached render"


def test_the_recent_list_is_capped_at_ten(con):
    files = {"wiki/index.md": "# Welcome\nhi\n", **{f"wiki/p{i:02}.md": f"# Page {i:02}\n" for i in range(14)}}
    make_wiki(con, files, {f"wiki/p{i:02}.md": 1_700_000_000 + i for i in range(14)})
    recent = con.client().get("/").text.split("최근 업데이트")[1].split("</ul>")[0]
    assert recent.count("<li>") == 10
    assert "Page 13" in recent and "Page 04" in recent and "Page 03" not in recent, "the ten newest"


def test_a_vault_with_another_folder_shows_that_folders_index(con):
    files = {"지식/위키/index.md": "# 환영\nCUSTOM FOLDER INTRO\n", "wiki/index.md": "# Wrong\nDEFAULT FOLDER INTRO\n"}
    make_wiki(con, files, wiki_dir="지식/위키")
    page = con.client().get("/").text
    assert "CUSTOM FOLDER INTRO" in page and "DEFAULT FOLDER INTRO" not in page


# --- anonymous endpoints after the 0.1.0 review: nothing below may be reachable ----------------------------------------------------------
@pytest.mark.parametrize(
    "name,body",
    [
        ("alt", "#public\n![#private](missing.png)\n\nALTSECRET\n"),
        ("embed", "#public\n![[Other|#private]]\n\nEMBEDSECRET\n"),
        ("code-sample", "---\ntags: []\n---\n# Doc\n\nALTCODE\n\n    add #private to it\n"),
    ],
)
def test_pages_with_a_private_marker_hidden_in_markup_are_absent_from_every_anonymous_surface(con, name, body):
    files = {"wiki/index.md": "# Welcome\nhello\n", f"wiki/{name}.md": body, "wiki/open.md": "# Open\nOPENWORD\n"}
    make_wiki(con, files)
    anon = con.client()
    word = {"alt": "ALTSECRET", "embed": "EMBEDSECRET", "code-sample": "ALTCODE"}[name]
    assert anon.get(f"/n/wiki/{name}").status_code == 404
    assert word not in anon.get("/").text and word not in anon.get(f"/api/search?q={word}").text
    assert f"wiki/{name}" not in anon.get("/api/graph").text
    assert "OPENWORD" in anon.get("/api/search?q=OPENWORD").text, "the public page is still there"


def test_a_big_note_cannot_publish_a_file_or_itself_through_its_body(con, tmp_path):
    from obsidian_share.vault.parser import MAX_TOKEN_PARSE_CHARS

    filler = "x " * (MAX_TOKEN_PARSE_CHARS // 2 + 5)
    files = {
        "wiki/index.md": "# Welcome\n",
        "wiki/big.md": f"# Big\nBIGWORD\n\n    ![sample](secret.png)\n\n{filler}\n",
        "wiki/secret.png": "x",
    }
    make_wiki(con, files)
    anon = con.client()
    assert anon.get("/assets/wiki/secret.png").status_code == 404
    assert "BIGWORD" not in anon.get("/api/search?q=BIGWORD").text
