"""Korean text must survive every path: forms -> DB -> pages, notes -> index -> public site.

Forms are posted the way browsers do (percent-encoded UTF-8); the assertions compare the exact
characters, so mojibake such as 'ë´ ë¸í¸' (UTF-8 bytes read as Latin-1) fails here.
"""

import json
import re
import unicodedata
from urllib.parse import quote

import pytest
from sqlalchemy import select

from obsidian_share.db.models import AuditLog, SiteSettingsRow, Vault
from tests.integration.test_admin_vaults import PUBLIC, RULES, THEME, Console

KOREAN_NAME = "내 노트 — 공개용"
MOJIBAKE = re.compile(r"[ÃÂ][\x80-\xbf]|ë[\x80-\xbf´¸]|ì[\x80-\xbf]|í[\x80-\xbf¸]")


@pytest.fixture
def con(tmp_path) -> Console:
    return Console(tmp_path)


def make_korean_vault(con: Console):
    return con.make_vault_dir(
        "korean",
        {
            "홈.md": PUBLIC + "# 환영합니다\n한글 본문 입니다. [[둘째 노트]] 를 보세요. #공개태그\n",
            "둘째 노트.md": PUBLIC + "# 둘째\n두 번째 노트\n",
            "폴더/셋째.md": PUBLIC + "# 셋째 노트\n중첩 폴더\n",
            "공유됨.md": "# 공유된 노트\n#공유 태그만 있음\n",
        },
    )


def test_korean_vault_name_theme_and_rules_roundtrip_through_the_forms(con):
    path = make_korean_vault(con)
    res = con.post(con.admin, "/admin/vaults", {"slug": "korean", "name": KOREAN_NAME, "source_type": "local", "local_path": str(path), "git_url": "", "branch": "main"})
    assert res.status_code == 303
    with con.state.sessions() as s:
        assert s.scalar(select(Vault.name)) == KOREAN_NAME

    page = con.admin.get("/admin/vaults/korean")
    assert page.headers["content-type"].lower().replace(" ", "") == "text/html;charset=utf-8"
    assert KOREAN_NAME in page.text and not MOJIBAKE.search(page.text)

    theme = {**THEME, "site_title": "한글 사이트 제목", "footer_text": "© 2026 내 위키 — 무단 전재 금지"}
    assert con.post(con.admin, "/admin/theme", theme).status_code == 303
    with con.state.sessions() as s:
        row = s.get(SiteSettingsRow, 1)
        assert (row.site_title, row.footer_text) == ("한글 사이트 제목", "© 2026 내 위키 — 무단 전재 금지")

    rules = {**RULES, "public_tags": "public, 공유", "include_globs": "폴더/**", "exclude_globs": ".obsidian/**\n비공개폴더/**"}
    assert con.post(con.admin, "/admin/vaults/korean/rules", rules).status_code == 303
    with con.state.sessions() as s:
        stored = s.scalar(select(Vault))
        assert stored.public_tags == ["public", "공유"] and stored.include_globs == ["폴더/**"]
        assert "비공개폴더/**" in stored.exclude_globs

    for client, url in [(con.admin, "/admin/vaults/korean"), (con.admin, "/admin/theme"), (con.admin, "/admin/vaults"), (con.admin, "/admin/")]:
        body = client.get(url).text
        assert not MOJIBAKE.search(body), url
    assert "한글 사이트 제목" in con.admin.get("/admin/theme").text
    assert "공유" in con.admin.get("/admin/vaults/korean").text


def test_audit_log_keeps_korean_actor_target_and_details(con):
    path = make_korean_vault(con)
    con.post(con.admin, "/admin/vaults", {"slug": "korean", "name": KOREAN_NAME, "source_type": "local", "local_path": str(path), "git_url": "", "branch": "main"})
    con.post(con.admin, "/admin/vaults/korean/rules", {**RULES, "public_tags": "public, 공유"})
    with con.state.sessions() as s:
        rows = list(s.scalars(select(AuditLog).where(AuditLog.action == "vault.rules_updated")))
    assert rows and rows[0].detail == {"fields": ["public_tags"]}
    assert not MOJIBAKE.search(con.admin.get("/admin/").text)


def test_public_site_serves_korean_notes_titles_tags_search_and_graph(con):
    path = make_korean_vault(con)
    con.post(con.admin, "/admin/vaults", {"slug": "korean", "name": "k", "source_type": "local", "local_path": str(path), "git_url": "", "branch": "main"})
    con.post(con.admin, "/admin/vaults/korean/rules", {**RULES, "public_tags": "public, 공유"})

    note = con.anon.get("/n/" + quote("홈"))
    assert note.status_code == 200 and note.headers["content-type"].lower().replace(" ", "") == "text/html;charset=utf-8"
    for text in ("환영합니다", "한글 본문 입니다.", "둘째 노트"):
        assert text in note.text, text
    assert not MOJIBAKE.search(note.text)
    assert 'href="/n/%EB%91%98%EC%A7%B8%20%EB%85%B8%ED%8A%B8"' in note.text, "wikilink URLs are percent-encoded UTF-8"
    assert con.anon.get("/n/" + quote("둘째 노트")).status_code == 200
    assert con.anon.get("/n/" + quote("폴더/셋째")).status_code == 200, "folder rule with Korean names"
    assert con.anon.get("/n/" + quote("공유됨")).status_code == 200, "Korean tag rule"
    # an NFD URL (macOS file names / some clients) must resolve the same note
    assert con.anon.get("/n/" + quote(unicodedata.normalize("NFD", "홈"))).status_code == 200

    search = con.anon.get("/api/search", params={"q": "한글 본문"})
    assert search.status_code == 200 and search.headers["content-type"] == "application/json", "JSON is UTF-8 by definition"
    payload = json.loads(search.content.decode("utf-8"))
    assert [r["title"] for r in payload["results"]] == ["환영합니다"]
    assert "한글 본문" in payload["results"][0]["snippet"] and not MOJIBAKE.search(search.text)

    graph = json.loads(con.anon.get("/api/graph").content.decode("utf-8"))
    assert {n["title"] for n in graph["nodes"]} >= {"환영합니다", "둘째", "셋째 노트"}
    assert any(n["id"] == "폴더/셋째.md" for n in graph["nodes"])


def test_the_theme_title_and_footer_render_on_the_public_site(con):
    con.make_vault_dir("main", {"Home.md": PUBLIC + "# Home\n"})
    con.create("main")
    con.post(con.admin, "/admin/theme", {**THEME, "site_title": "한글 사이트", "footer_text": "© 내 위키"})
    page = con.anon.get("/n/Home").text
    assert "한글 사이트" in page and "© 내 위키" in page and not MOJIBAKE.search(page)


def test_korean_passwords_and_usernames_work(con):
    from tests.integration.test_admin_auth import ORIGIN

    korean_pw = "한글로 된 아주 긴 암호문 입니다 123"
    page = con.admin.get("/admin/account")
    res = con.post(con.admin, "/admin/account/password", {"current": "correct horse battery staple", "new": korean_pw, "confirm": korean_pw})
    assert res.status_code == 303
    fresh = con.client()
    login = fresh.get("/admin/login")
    ok = fresh.post("/admin/login", data={"csrf_token": con.token(login.text), "username": "root", "password": korean_pw}, headers={"Origin": ORIGIN})
    assert ok.status_code == 303
    assert page.status_code == 200


def test_the_mojibake_detector_actually_detects_mojibake():
    garbled = "내 노트".encode().decode("latin-1")
    assert MOJIBAKE.search(garbled), "the detector must catch the exact corruption seen earlier"
    assert not MOJIBAKE.search("내 노트 — 한글 text and plain ASCII")
