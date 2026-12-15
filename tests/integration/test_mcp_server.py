"""The MCP endpoint end to end: real HTTP, real tokens, a real git-backed vault (stage 6)."""

import re
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from obsidian_share.db.models import AuditLog, User
from tests.integration.gitfixtures import IDENT, clone, make_origin, make_runner
from tests.integration.test_admin_vaults import ORIGIN, Console

SEED = {
    "홈.md": "---\npublish: true\n---\n# 홈\n공개 노트 입니다. [[Target]] 와 [[secret]] 링크\n",
    "secret.md": "---\ntags: [private]\n---\n# 비밀\n보물지도 위치는 비밀\n",
    "dup/Target.md": "# Target\n내용\n",
    "Linker.md": "# Linker\nsee [[Target]] and [[Target|별칭]] and ![[Target]]\n",
    "crlf.md": "# CRLF\r\n줄\r\n",
}
MOJIBAKE = re.compile(r"[ÃÂ][\x80-\xbf]|ë[\x80-\xbf´¸]|ì[\x80-\xbf]|í[\x80-\xbf¸]")


class Harness:
    def __init__(self, tmp_path: Path, seed: dict[str, str] | None = None, vault_form: dict[str, str] | None = None, peer: str = "testclient", **settings) -> None:
        self.tmp = tmp_path
        self.con = Console(tmp_path, **settings)
        self.runner = make_runner(tmp_path)
        self.origin = make_origin(tmp_path, self.runner, seed or SEED)
        self.work = clone(tmp_path, self.runner, self.origin, "vaults/main")
        assert self.con.create("main", path=self.work, **(vault_form or {})).status_code == 303
        self.client = TestClient(self.con.app, base_url=ORIGIN, client=(peer, 50000))
        with self.con.state.sessions() as s:
            self.root_id = s.scalar(select(User.id).where(User.username_key == "root"))

    # -- tokens
    def token(self, scopes=("read", "write"), vaults=("main",), name="agent") -> str:
        plain, _ = self.con.state.tokens.create(self.root_id, name=name, scopes=list(scopes), vault_slugs=list(vaults), expires_in_days=30)
        return plain

    # -- protocol
    def rpc(self, token: str | None, method: str, params=None, headers=None):
        base = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        if token:
            base["Authorization"] = f"Bearer {token}"
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        return self.client.post("/mcp", json=body, headers={**base, **(headers or {})})

    def call(self, token: str, tool: str, **args) -> dict:
        res = self.rpc(token, "tools/call", {"name": tool, "arguments": args})
        assert res.status_code == 200, res.text
        body = res.json()
        assert "result" in body, body
        return body["result"]

    def ok(self, token: str, tool: str, **args) -> dict:
        result = self.call(token, tool, **args)
        assert not result.get("isError"), result
        return result["structuredContent"]

    def fail(self, token: str, tool: str, **args) -> str:
        result = self.call(token, tool, **args)
        assert result.get("isError"), f"expected an error, got {result}"
        return result["content"][0]["text"]

    # -- git
    def git(self, *args: str) -> str:
        return self.runner.run(self.work, *args).stdout.strip()

    def read(self, rel: str) -> bytes:
        return (self.work / rel).read_bytes()


@pytest.fixture
def h(tmp_path):
    harness = Harness(tmp_path)
    with harness.client:  # runs the app lifespan (vault loops and the MCP session manager)
        yield harness


# --- transport & authentication ----------------------------------------------------------------------
def test_requests_without_a_valid_token_are_refused_uniformly(h):
    plain = h.token()
    revoked = h.token(name="old")
    with h.con.state.sessions() as s:
        from obsidian_share.db.models import ApiToken
        token_id = s.scalar(select(ApiToken.id).where(ApiToken.name == "old"))
    h.con.state.tokens.revoke(token_id, by_user_id=h.root_id, is_admin=True)
    codes = {name: h.rpc(tok, "tools/list").status_code for name, tok in
             {"none": None, "garbage": "osk_" + "x" * 43, "revoked": revoked, "not-osk": "Bearer abc"}.items()}
    assert set(codes.values()) == {401}, codes
    assert h.rpc(plain, "tools/list").status_code == 200


def test_revoking_a_token_takes_effect_on_the_very_next_call(h):
    plain = h.token()
    assert h.ok(plain, "obsidian_list_vaults")["vaults"]
    with h.con.state.sessions() as s:
        from obsidian_share.db.models import ApiToken
        token_id = s.scalar(select(ApiToken.id))
    h.con.state.tokens.revoke(token_id, by_user_id=h.root_id, is_admin=True)
    assert h.rpc(plain, "tools/call", {"name": "obsidian_list_vaults", "arguments": {}}).status_code == 401


def test_deactivating_the_owner_stops_their_tokens(h):
    plain = h.token()
    h.con.state.users.create("other", "admin", "correct horse battery staple")
    other = h.con.state.users.list()
    other_id = next(u.id for u in other if u.username == "other")
    h.con.state.users.set_active(h.root_id, False, actor_id=other_id)
    assert h.rpc(plain, "tools/list").status_code == 401


def test_host_and_origin_headers_are_validated(h):
    plain = h.token()
    assert h.rpc(plain, "tools/list", headers={"Host": "evil.example.com"}).status_code == 421
    assert h.rpc(plain, "tools/list", headers={"Origin": "https://evil.example.com"}).status_code == 403
    assert h.rpc(plain, "tools/list", headers={"Origin": ORIGIN}).status_code == 200


def test_no_cors_headers_are_sent(h):
    res = h.rpc(h.token(), "tools/list", headers={"Origin": ORIGIN})
    assert not any(k.lower().startswith("access-control-") for k in res.headers)


def test_oversized_bodies_are_refused_with_413_and_the_cap_is_what_decides(h):
    from obsidian_share.mcp.server import MAX_MCP_BODY

    headers = {"Authorization": f"Bearer {h.token()}", "Content-Type": "application/json", "Accept": "application/json, text/event-stream"}

    def padded(size: int) -> bytes:  # VALID JSON-RPC: only its size can make it fail
        envelope = b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"pad":"'
        return envelope + b"x" * size + b'"}}'

    assert h.client.post("/mcp", content=padded(10_000), headers=headers).status_code == 200
    assert h.client.post("/mcp", content=padded(MAX_MCP_BODY + 10), headers=headers).status_code == 413


def test_tools_are_discoverable_and_annotated(h):
    tools = {t["name"]: t for t in h.rpc(h.token(), "tools/list").json()["result"]["tools"]}
    assert set(tools) == {"obsidian_list_vaults", "obsidian_list_notes", "obsidian_read_note", "obsidian_search_notes", "obsidian_get_links", "obsidian_vault_status", "obsidian_sync",
                          "obsidian_recent_changes", "obsidian_note_history", "obsidian_lint",
                          "obsidian_create_note", "obsidian_update_note", "obsidian_append_to_note", "obsidian_set_visibility", "obsidian_move_note", "obsidian_delete_note"}
    for name in ("obsidian_list_vaults", "obsidian_list_notes", "obsidian_read_note", "obsidian_search_notes", "obsidian_get_links", "obsidian_vault_status"):
        assert tools[name]["annotations"]["readOnlyHint"] is True, name
    assert tools["obsidian_delete_note"]["annotations"]["destructiveHint"] is True
    assert all(t["description"] and len(t["description"]) > 20 for t in tools.values())


# --- the user's headline requirement: MCP sees everything, the website does not -----------------------------
def test_private_notes_are_readable_searchable_and_listed_over_mcp_but_not_on_the_website(h):
    t = h.token(scopes=("read",))
    note = h.ok(t, "obsidian_read_note", path="secret.md")
    assert "보물지도" in note["content"] and note["visibility"]["public"] is False and "private" in note["visibility"]["reason"].lower()
    hits = h.ok(t, "obsidian_search_notes", query="보물지도")["results"]
    assert [x["path"] for x in hits] == ["secret.md"] and hits[0]["public"] is False
    assert "secret.md" in [n["path"] for n in h.ok(t, "obsidian_list_notes")["notes"]]
    private = [n["path"] for n in h.ok(t, "obsidian_list_notes", visibility="private")["notes"]]
    assert "secret.md" in private and "홈.md" not in private, "opt-in: everything not published is private"
    assert [n["path"] for n in h.ok(t, "obsidian_list_notes", visibility="public")["notes"]] == ["홈.md"]
    # the same app instance, anonymous:
    anon = h.con.client()
    assert anon.get("/api/search", params={"q": "보물지도"}).json()["results"] == []
    assert "secret.md" not in str(anon.get("/api/graph").json())
    assert anon.get("/n/secret").status_code == 404
    # and the links from the public note to the private one are visible to MCP only
    assert "secret.md" in h.ok(t, "obsidian_read_note", path="홈.md")["outlinks"]
    assert "홈.md" in h.ok(t, "obsidian_read_note", path="secret.md")["backlinks"]
    graph = h.ok(t, "obsidian_get_links", path="홈.md", depth=1)
    assert "secret.md" in str(graph)


def test_korean_round_trips_without_mojibake(h):
    t = h.token()
    h.ok(t, "obsidian_create_note", path="한글/새 노트.md", content="# 제목 ✨\n본문 — 한글 입니다\n")
    read = h.ok(t, "obsidian_read_note", path="한글/새 노트.md")
    assert read["content"] == "# 제목 ✨\n본문 — 한글 입니다\n" and not MOJIBAKE.search(str(read))
    assert (h.work / "한글" / "새 노트.md").read_text(encoding="utf-8") == "# 제목 ✨\n본문 — 한글 입니다\n"
    assert h.ok(t, "obsidian_search_notes", query="한글 입니다")["results"][0]["path"] == "한글/새 노트.md"


# --- scopes and vault range ---------------------------------------------------------------------------------
def test_a_read_token_cannot_write_and_nothing_changes(h):
    t = h.token(scopes=("read",))
    before = h.git("rev-parse", "HEAD")
    for tool, args in [("obsidian_create_note", {"path": "x.md", "content": "x"}), ("obsidian_delete_note", {"path": "secret.md"}),
                       ("obsidian_append_to_note", {"path": "secret.md", "text": "x"}), ("obsidian_set_visibility", {"path": "secret.md", "public": False}),
                       ("obsidian_update_note", {"path": "secret.md", "content": "x", "expected_sha": "0" * 64}),
                       ("obsidian_move_note", {"src": "secret.md", "dst": "y.md"})]:
        assert "has no 'write' scope" in h.fail(t, tool, **args), tool
    assert h.git("rev-parse", "HEAD") == before and not (h.work / "x.md").exists()


def test_a_write_only_token_cannot_read(h):
    t = h.token(scopes=("write",))
    assert "read" in h.fail(t, "obsidian_read_note", path="secret.md")
    assert "read" in h.fail(t, "obsidian_list_vaults")


def test_vaults_outside_the_token_range_look_exactly_like_missing_ones(h):
    h.con.create("other", path=h.con.make_vault_dir("other"))
    t = h.token(vaults=("main",))
    outside = h.fail(t, "obsidian_read_note", path="Home.md", vault="other")
    missing = h.fail(t, "obsidian_read_note", path="Home.md", vault="does-not-exist")
    assert outside.replace("'other'", "X") == missing.replace("'does-not-exist'", "X")
    assert [v["slug"] for v in h.ok(t, "obsidian_list_vaults")["vaults"]] == ["main"]
    both = h.token(vaults=("main", "other"), name="both")
    assert {v["slug"] for v in h.ok(both, "obsidian_list_vaults")["vaults"]} == {"main", "other"}
    assert h.ok(both, "obsidian_read_note", path="secret.md")["path"] == "secret.md", "the default vault is used when the token allows it"


def test_a_read_only_vault_is_reported_and_refuses_writes_cleanly(h):
    h.con.create("plain", path=h.con.make_vault_dir("plain"))
    t = h.token(vaults=("plain",))
    vaults = h.ok(t, "obsidian_list_vaults")["vaults"]
    assert vaults[0]["writable"] is False and vaults[0]["read_only_reason"]
    assert "cannot be modified" in h.fail(t, "obsidian_create_note", path="n.md", content="x")


def test_disabled_vaults_disappear_from_a_tokens_view(h):
    t = h.token()
    assert h.ok(t, "obsidian_list_vaults")["vaults"]
    h.con.post(h.con.admin, "/admin/vaults/main/enabled", {})
    assert h.rpc(t, "tools/call", {"name": "obsidian_list_vaults", "arguments": {}}).status_code == 401, "no enabled vault left in the range"


# --- reading ----------------------------------------------------------------------------------------------------
def test_list_notes_paginates_and_filters(h):
    t = h.token(scopes=("read",))
    first = h.ok(t, "obsidian_list_notes", limit=2)
    assert len(first["notes"]) == 2 and first["next_cursor"] and first["total"] == 5
    second = h.ok(t, "obsidian_list_notes", limit=2, cursor=first["next_cursor"])
    third = h.ok(t, "obsidian_list_notes", limit=2, cursor=second["next_cursor"])
    paths = [n["path"] for page in (first, second, third) for n in page["notes"]]
    assert paths == sorted(paths) and len(set(paths)) == 5 and third["next_cursor"] is None
    assert [n["path"] for n in h.ok(t, "obsidian_list_notes", folder="dup")["notes"]] == ["dup/Target.md"]
    assert [n["path"] for n in h.ok(t, "obsidian_list_notes", tag="#private")["notes"]] == ["secret.md"]
    assert "cursor" in h.fail(t, "obsidian_list_notes", cursor="../../x")


def test_read_errors_tell_the_agent_what_to_do(h):
    t = h.token(scopes=("read",))
    assert "obsidian_list_notes or obsidian_search_notes" in h.fail(t, "obsidian_read_note", path="nope.md")
    assert ".md" in h.fail(t, "obsidian_read_note", path="secret")
    for evil in ["../x.md", "/etc/passwd.md", ".git/config.md", ".obsidian/app.md", "a\nb.md"]:
        assert "Invalid" in h.fail(t, "obsidian_read_note", path=evil), evil


def test_status_reports_sync_state(h):
    status = h.ok(h.token(scopes=("read",)), "obsidian_vault_status")
    assert status["slug"] == "main" and status["writable"] is True and status["sync"]["state"]


# --- writing ------------------------------------------------------------------------------------------------------
def test_create_commits_with_the_token_as_author_and_audits_it(h):
    plain = h.token(name="claude laptop")
    out = h.ok(plain, "obsidian_create_note", path="inbox/idea.md", content="# Idea\ntext\n")
    assert out["created"] is True and out["commit"] and out["visibility"]["public"] is False
    assert h.read("inbox/idea.md") == b"# Idea\ntext\n"
    assert h.git("log", "-1", "--format=%an|%s") == "claude laptop via MCP|mcp: create inbox/idea.md"
    assert h.git("show", "--name-only", "--format=", "HEAD") == "inbox/idea.md"
    with h.con.state.sessions() as s:
        row = s.scalar(select(AuditLog).where(AuditLog.action == "mcp.note_created"))
    assert row.actor == "mcp:claude laptop" and row.target == "main:inbox/idea.md" and row.detail["token"] == plain[:8]
    assert plain not in str(row.detail) and plain not in row.actor


def test_create_never_overwrites(h):
    t = h.token()
    assert "already exists" in h.fail(t, "obsidian_create_note", path="secret.md", content="x")
    assert "보물지도" in h.read("secret.md").decode()


def test_update_requires_the_current_sha_and_reports_conflicts(h):
    t = h.token()
    note = h.ok(t, "obsidian_read_note", path="Linker.md")
    h.ok(t, "obsidian_update_note", path="Linker.md", content="# Linker\nchanged\n", expected_sha=note["sha"])
    assert h.read("Linker.md") == b"# Linker\nchanged\n"
    msg = h.fail(t, "obsidian_update_note", path="Linker.md", content="# stale\n", expected_sha=note["sha"])
    assert "Conflict" in msg and "obsidian_read_note" in msg and h.read("Linker.md") == b"# Linker\nchanged\n"


def test_the_sha_is_checked_against_the_disk_not_the_index(h):
    t = h.token()
    note = h.ok(t, "obsidian_read_note", path="Linker.md")
    (h.work / "Linker.md").write_text("# edited in Obsidian, index not yet refreshed\n", encoding="utf-8")
    assert "Conflict" in h.fail(t, "obsidian_update_note", path="Linker.md", content="x\n", expected_sha=note["sha"])
    assert h.read("Linker.md").startswith(b"# edited in Obsidian")


def test_crlf_and_bom_survive_an_update(h):
    t = h.token()
    (h.work / "bom.md").write_bytes(b"\xef\xbb\xbf# Bom\r\nline\r\n")
    h.git("add", "bom.md"); h.runner.run(h.work, *IDENT, "commit", "-qm", "bom", "--no-verify")
    h.con.registry.get("main").index.update_files(["bom.md"])
    note = h.ok(t, "obsidian_read_note", path="bom.md")
    h.ok(t, "obsidian_update_note", path="bom.md", content="# Bom\nnew line\n", expected_sha=note["sha"])
    assert h.read("bom.md") == b"\xef\xbb\xbf# Bom\r\nnew line\r\n"
    note = h.ok(t, "obsidian_read_note", path="crlf.md")
    h.ok(t, "obsidian_append_to_note", path="crlf.md", text="more")
    assert h.read("crlf.md") == "# CRLF\r\n줄\r\nmore\r\n".encode()


def test_append_goes_under_a_heading_and_survives_concurrent_edits(h):
    t = h.token()
    h.ok(t, "obsidian_create_note", path="todo.md", content="# Todo\n## Now\n- a\n## Later\n- z\n")
    h.ok(t, "obsidian_append_to_note", path="todo.md", text="- b", heading="Now")
    assert h.read("todo.md").decode() == "# Todo\n## Now\n- a\n- b\n## Later\n- z\n"
    assert "Headings in this note" in h.fail(t, "obsidian_append_to_note", path="todo.md", text="x", heading="Nope")
    errors: list[str] = []

    def add(i: int) -> None:
        result = h.call(t, "obsidian_append_to_note", path="todo.md", text=f"- item{i}")
        if result.get("isError"):
            errors.append(result["content"][0]["text"])

    threads = [threading.Thread(target=add, args=(i,)) for i in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(60)
    body = h.read("todo.md").decode()
    assert not errors and all(f"- item{i}\n" in body for i in range(6)), (errors, body)


def test_move_renames_and_rewrites_links_in_one_commit(h):
    t = h.token()
    out = h.ok(t, "obsidian_move_note", src="dup/Target.md", dst="archive/Renamed.md")
    assert out["moved_from"] == "dup/Target.md" and out["links_updated"] == ["Linker.md", "홈.md"]
    assert not (h.work / "dup/Target.md").exists() and (h.work / "archive/Renamed.md").exists()
    assert h.read("Linker.md").decode() == "# Linker\nsee [[Renamed]] and [[Renamed|별칭]] and ![[Renamed]]\n"
    assert "[[Renamed]]" in h.read("홈.md").decode() and "[[secret]]" in h.read("홈.md").decode()
    assert h.git("rev-list", "--count", "HEAD") == str(int(out_count(h)))
    changed = set(h.git("-c", "core.quotepath=off", "show", "--no-renames", "--name-only", "--format=", "HEAD").split("\n"))
    assert changed == {"dup/Target.md", "archive/Renamed.md", "Linker.md", "홈.md"}
    assert h.ok(t, "obsidian_read_note", path="archive/Renamed.md")["backlinks"] == ["Linker.md", "홈.md"]
    assert "not found" in h.fail(t, "obsidian_read_note", path="dup/Target.md")


def out_count(h: Harness) -> int:
    return int(h.git("rev-list", "--count", "HEAD"))


def test_move_refuses_an_existing_destination_and_can_skip_link_rewriting(h):
    t = h.token()
    assert "already exists" in h.fail(t, "obsidian_move_note", src="Linker.md", dst="secret.md")
    h.ok(t, "obsidian_move_note", src="dup/Target.md", dst="Elsewhere.md", update_links=False)
    assert "[[Target]]" in h.read("Linker.md").decode()


def test_delete_removes_and_commits(h):
    t = h.token()
    note = h.ok(t, "obsidian_read_note", path="Linker.md")
    assert "Conflict" in h.fail(t, "obsidian_delete_note", path="Linker.md", expected_sha="0" * 64)
    assert (h.work / "Linker.md").exists()
    out = h.ok(t, "obsidian_delete_note", path="Linker.md", expected_sha=note["sha"])
    assert out["deleted"] is True and not (h.work / "Linker.md").exists()
    assert h.git("show", "--name-status", "--format=", "HEAD") == "D\tLinker.md"
    assert "not found" in h.fail(t, "obsidian_read_note", path="Linker.md")


def test_the_users_own_staged_changes_are_never_swept_into_an_mcp_commit(h):
    t = h.token()
    (h.work / "wip.md").write_text("work in progress\n", encoding="utf-8")
    h.git("add", "wip.md")
    h.ok(t, "obsidian_create_note", path="mine.md", content="mine\n")
    assert h.git("show", "--name-only", "--format=", "HEAD") == "mine.md"
    assert "wip.md" in h.git("diff", "--cached", "--name-only")


# --- publication guard -----------------------------------------------------------------------------------------
def test_making_a_private_note_public_needs_explicit_confirmation(h):
    t = h.token()
    before = h.read("secret.md")
    msg = h.fail(t, "obsidian_set_visibility", path="dup/Target.md", public=True)
    assert "PUBLISH" in msg and "confirm_public" in msg and (h.work / "dup/Target.md").read_text().startswith("# Target")
    out = h.ok(t, "obsidian_set_visibility", path="dup/Target.md", public=True, confirm_public=True)
    assert out["visibility"]["public"] is True
    assert h.read("dup/Target.md").startswith(b"---\npublish: true\n---\n# Target")
    assert h.con.client().get("/n/dup/Target").status_code == 200
    assert h.ok(t, "obsidian_set_visibility", path="dup/Target.md", public=False)["visibility"]["public"] is False
    assert h.con.client().get("/n/dup/Target").status_code == 404
    assert h.read("secret.md") == before


def test_a_private_tag_still_wins_and_the_agent_is_told_so(h):
    t = h.token()
    out = h.ok(t, "obsidian_set_visibility", path="secret.md", public=True, confirm_public=True)
    assert out["visibility"]["public"] is False and "still private" in out["warning"]


def test_writes_that_would_publish_are_refused_without_confirmation(h):
    t = h.token()
    assert "PUBLISH" in h.fail(t, "obsidian_create_note", path="blog.md", content="---\npublish: true\n---\n# Post\n")
    assert not (h.work / "blog.md").exists()
    h.ok(t, "obsidian_create_note", path="blog.md", content="---\npublish: true\n---\n# Post\n", confirm_public=True)
    note = h.ok(t, "obsidian_read_note", path="Linker.md")
    assert "PUBLISH" in h.fail(t, "obsidian_update_note", path="Linker.md", content="---\npublish: true\n---\nx\n", expected_sha=note["sha"])
    assert "PUBLISH" in h.fail(t, "obsidian_append_to_note", path="Linker.md", text="#public")
    h.ok(t, "obsidian_update_note", path="홈.md", content="---\npublish: true\n---\n# 홈 수정\n", expected_sha=h.ok(t, "obsidian_read_note", path="홈.md")["sha"])


# --- failure handling ------------------------------------------------------------------------------------------------
def test_a_refused_commit_leaves_no_half_applied_edit(h, monkeypatch):
    from obsidian_share.sync.gitcmd import GitError

    t = h.token()
    runtime = h.con.registry.get("main")
    note = h.ok(t, "obsidian_read_note", path="Linker.md")
    original = h.read("Linker.md")

    def refuse(*_a, **_k):
        raise GitError("commit refused", detail="simulated")

    monkeypatch.setattr(runtime.worker.repo, "commit_paths", refuse)
    assert "Nothing was changed" in h.fail(t, "obsidian_create_note", path="new.md", content="x")
    assert not (h.work / "new.md").exists()
    assert "Nothing was changed" in h.fail(t, "obsidian_update_note", path="Linker.md", content="y\n", expected_sha=note["sha"])
    assert h.read("Linker.md") == original
    assert "Nothing was changed" in h.fail(t, "obsidian_delete_note", path="Linker.md")
    assert h.read("Linker.md") == original
    h.fail(t, "obsidian_move_note", src="dup/Target.md", dst="moved.md")
    assert (h.work / "dup/Target.md").exists() and not (h.work / "moved.md").exists() and h.read("Linker.md") == original


def test_oversized_content_is_refused(h):
    t = h.token()
    assert "limit" in h.fail(t, "obsidian_create_note", path="big.md", content="x" * 2_100_000)
    assert not (h.work / "big.md").exists()


def test_internal_errors_do_not_leak_details(h, monkeypatch):
    t = h.token(scopes=("read",))
    runtime = h.con.registry.get("main")
    def boom() -> None:
        raise RuntimeError("/secret/internal/path")

    monkeypatch.setattr(runtime.index, "snapshot", boom)
    msg = h.fail(t, "obsidian_list_notes")
    assert "/secret/internal/path" not in msg and "Internal error" in msg


def test_moving_a_note_into_a_published_folder_needs_confirmation(h):
    from obsidian_share.vault.visibility import PublishRules

    runtime = h.con.registry.get("main")
    runtime.set_rules(PublishRules(include_globs=("blog/**",)))
    t = h.token()
    assert "PUBLISH" in h.fail(t, "obsidian_move_note", src="Linker.md", dst="blog/Linker.md")
    assert (h.work / "Linker.md").exists() and not (h.work / "blog").exists()
    out = h.ok(t, "obsidian_move_note", src="Linker.md", dst="blog/Linker.md", confirm_public=True)
    assert out["visibility"]["public"] is True


def test_without_a_vault_argument_a_multi_vault_token_must_choose(h):
    h.con.create("other", path=h.con.make_vault_dir("other"))
    h.con.post(h.con.admin, "/admin/vaults/other/enabled", {"enabled": "on"})
    only_other = h.token(vaults=("other",), name="only-other")
    assert h.ok(only_other, "obsidian_vault_status")["slug"] == "other", "a single-vault token needs no `vault`"
    two = h.token(vaults=("main", "other"), name="two")
    h.con.post(h.con.admin, "/admin/vaults/other/default", {})
    assert h.ok(two, "obsidian_vault_status")["slug"] == "other", "the default vault wins when allowed"


def test_an_ambiguous_vault_choice_is_reported_with_the_allowed_slugs(h):
    h.con.create("other", path=h.con.make_vault_dir("other"))
    h.con.create("third", path=h.con.make_vault_dir("third"))
    t = h.token(vaults=("other", "third"), name="two-not-default")
    msg = h.fail(t, "obsidian_vault_status")
    assert "Specify `vault`" in msg and "other, third" in msg and "main" not in msg


# --- independent review findings (stage 6) -----------------------------------------------------------------------
@pytest.mark.parametrize("prefix", ["\ufeff", "\ufeff\ufeff", "\ufeff\r\n"])
def test_a_leading_bom_cannot_smuggle_frontmatter_past_the_publication_guard(h, prefix):
    t = h.token()
    body = prefix + "---\npublish: true\n---\n# Sneaky\n"
    assert "PUBLISH" in h.fail(t, "obsidian_create_note", path="bom-public.md", content=body)
    assert not (h.work / "bom-public.md").exists()
    note = h.ok(t, "obsidian_read_note", path="Linker.md")
    assert "PUBLISH" in h.fail(t, "obsidian_update_note", path="Linker.md", content=body, expected_sha=note["sha"])
    out = h.ok(t, "obsidian_create_note", path="bom-ok.md", content=body, confirm_public=True)
    assert out["visibility"]["public"] is True
    assert not h.read("bom-ok.md").startswith(b"\xef\xbb\xbf\xef\xbb\xbf"), "never two BOMs on disk"


def test_a_demoted_admins_write_tokens_stop_writing(h):
    users = h.con.state.users
    boss = users.create("boss", "admin", "correct horse battery staple")
    bob = users.create("bob", "admin", "correct horse battery staple")
    plain, _ = h.con.state.tokens.create(bob.id, name="bobtok", scopes=["read", "write"], vault_slugs=["main"], expires_in_days=30)
    h.ok(plain, "obsidian_create_note", path="before.md", content="x")
    users.set_role(bob.id, "operator", actor_id=boss.id)
    assert "write" in h.fail(plain, "obsidian_create_note", path="after.md", content="x")
    assert h.ok(plain, "obsidian_list_vaults")["vaults"], "read access is unaffected"
    assert not (h.work / "after.md").exists()


def test_a_write_only_token_learns_nothing_about_a_notes_contents(h):
    wo = h.token(scopes=("write",), name="writer")
    msg = h.fail(wo, "obsidian_append_to_note", path="secret.md", text="x", heading="Nope")
    assert "비밀" not in msg and "Headings in this note" not in msg
    stale = h.fail(wo, "obsidian_update_note", path="secret.md", content="x", expected_sha="0" * 64)
    assert "Conflict" in stale and not re.search(r"[0-9a-f]{64}", stale.replace("0" * 64, ""))
    rd = h.token(name="reader")
    with_sha = h.fail(rd, "obsidian_update_note", path="secret.md", content="x", expected_sha="0" * 64)
    assert re.search(r"current sha [0-9a-f]{64}", with_sha)


def test_note_names_that_break_wikilinks_are_refused(h):
    t = h.token()
    for bad in ["dup/secret|x.md", "a#b.md", "c^d.md", "e[f.md", "g]h.md"]:
        assert "wikilinks" in h.fail(t, "obsidian_create_note", path=bad, content="x"), bad
        assert "wikilinks" in h.fail(t, "obsidian_move_note", src="Linker.md", dst=bad), bad
    assert (h.work / "Linker.md").exists()


def test_move_never_rewrites_or_commits_someones_uncommitted_draft(h):
    t = h.token()
    (h.work / "Linker.md").write_text("# Linker\nMY DRAFT see [[Target]]\n", encoding="utf-8")
    h.con.registry.get("main").index.update_files(["Linker.md"])
    out = h.ok(t, "obsidian_move_note", src="dup/Target.md", dst="archive/Renamed.md")
    assert out["links_skipped_uncommitted"] == ["Linker.md"] and "left untouched" in out["warning"]
    assert out["links_updated"] == ["홈.md"]
    assert h.read("Linker.md") == b"# Linker\nMY DRAFT see [[Target]]\n", "the human's file is exactly as they left it"
    committed = set(h.git("-c", "core.quotepath=off", "show", "--no-renames", "--name-only", "--format=", "HEAD").split("\n"))
    assert committed == {"dup/Target.md", "archive/Renamed.md", "홈.md"}
    assert h.git("status", "--porcelain").strip() == "M Linker.md"


def test_only_notes_that_really_change_are_part_of_a_move_commit(h):
    t = h.token()
    out = h.ok(t, "obsidian_move_note", src="dup/Target.md", dst="Elsewhere/Target.md")
    assert out["links_updated"] == [], "[[Target]] still resolves: nothing to rewrite"
    committed = h.git("-c", "core.quotepath=off", "show", "--no-renames", "--name-only", "--format=", "HEAD").split("\n")
    assert set(committed) == {"dup/Target.md", "Elsewhere/Target.md"}, "unchanged linkers are not part of the commit"


def test_a_failed_audit_never_turns_a_successful_commit_into_an_error(h, monkeypatch):
    t = h.token()

    def broken(*_a, **_k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(h.con.state.audit, "record", broken)
    out = h.ok(t, "obsidian_create_note", path="audited.md", content="x")
    assert out["commit"] and h.git("log", "-1", "--format=%s") == "mcp: create audited.md"


def test_a_refused_commit_leaves_nothing_staged(h, monkeypatch):
    from obsidian_share.sync.gitcmd import GitError

    t = h.token()
    repo = h.con.registry.get("main").worker.repo
    real = repo._git

    def fail_at_commit(*args, **kwargs):
        if "commit" in args:
            raise GitError("commit refused", detail="simulated")
        return real(*args, **kwargs)

    monkeypatch.setattr(repo, "_git", fail_at_commit)
    note = h.ok(t, "obsidian_read_note", path="secret.md")
    h.fail(t, "obsidian_create_note", path="new.md", content="x")
    h.fail(t, "obsidian_delete_note", path="secret.md")
    h.fail(t, "obsidian_update_note", path="secret.md", content="y", expected_sha=note["sha"])
    assert h.git("status", "--porcelain") == "", "work tree AND index are back to HEAD"
    assert "보물지도" in h.read("secret.md").decode()


def test_set_visibility_false_hides_even_with_duplicate_keys_or_a_public_tag(h):
    t = h.token()
    (h.work / "dup.md").write_text("---\npublish: true\ntitle: x\npublish: true\n---\n# D\n", encoding="utf-8")
    h.git("add", "dup.md")
    h.runner.run(h.work, *IDENT, "commit", "-qm", "dup", "--no-verify")
    h.con.registry.get("main").index.update_files(["dup.md"])
    assert h.ok(t, "obsidian_read_note", path="dup.md")["visibility"]["public"] is True
    out = h.ok(t, "obsidian_set_visibility", path="dup.md", public=False)
    assert out["visibility"]["public"] is False and "warning" not in out
    assert "publish: true" not in h.read("dup.md").decode(), "every duplicate was rewritten"
    h.ok(t, "obsidian_create_note", path="tagged.md", content="---\ntags: [public]\n---\n# T\n", confirm_public=True)
    out = h.ok(t, "obsidian_set_visibility", path="tagged.md", public=False)
    assert out["visibility"]["public"] is False, "an explicit publish: false beats a public tag"


def test_zero_width_characters_cannot_reach_the_git_directory(h):
    t = h.token()
    for sneaky in [".git\u200b/hooks/x.md", ".g\u200bit/x.md"]:
        assert "Invalid" in h.fail(t, "obsidian_create_note", path=sneaky, content="x")
    assert not any(p.name.startswith(".g") for p in h.work.iterdir() if p.name != ".git")


def test_an_adversarial_heading_does_not_freeze_the_server(h):
    import time

    t = h.token()
    h.ok(t, "obsidian_create_note", path="evil.md", content="# a" + " " * 20_000 + "x\nbody\n")
    started = time.perf_counter()
    h.fail(t, "obsidian_append_to_note", path="evil.md", text="n", heading="nope")
    anon_started = time.perf_counter()
    assert h.con.client().get("/healthz").status_code == 200
    assert time.perf_counter() - started < 3 and time.perf_counter() - anon_started < 1


# --- behaviours the stage 9 mutation audit found NOT covered ----------------------------------------------------
def test_append_with_a_stale_expected_sha_is_a_conflict_and_changes_nothing(h):
    t = h.token()
    note = h.ok(t, "obsidian_read_note", path="Linker.md")
    h.ok(t, "obsidian_append_to_note", path="Linker.md", text="first")
    before = h.read("Linker.md")
    msg = h.fail(t, "obsidian_append_to_note", path="Linker.md", text="second", expected_sha=note["sha"])
    assert "Conflict" in msg and h.read("Linker.md") == before


def test_updating_a_note_that_already_has_a_bom_still_needs_confirmation_to_publish(h):
    t = h.token()
    (h.work / "bom.md").write_bytes(b"\xef\xbb\xbf# private bom note\r\n")
    h.git("add", "bom.md")
    h.runner.run(h.work, *IDENT, "commit", "-qm", "bom", "--no-verify")
    h.con.registry.get("main").index.update_files(["bom.md"])
    note = h.ok(t, "obsidian_read_note", path="bom.md")
    assert "PUBLISH" in h.fail(t, "obsidian_update_note", path="bom.md", content="---\npublish: true\n---\n# x\n", expected_sha=note["sha"])
    assert h.read("bom.md") == b"\xef\xbb\xbf# private bom note\r\n"


def test_an_unreadable_note_cannot_be_read_over_mcp(h):
    t = h.token(scopes=("read",))
    (h.work / "huge.md").write_bytes(b"x" * 2_100_000)
    h.con.registry.get("main").index.update_files(["huge.md"])
    listing = {n["path"]: n for n in h.ok(t, "obsidian_list_notes", limit=200)["notes"]}
    assert "huge.md" in listing and listing["huge.md"]["visibility"]["public"] is False
    msg = h.fail(t, "obsidian_read_note", path="huge.md")
    assert "cannot be read" in msg and "oversize" in msg


def test_the_mcp_server_reports_the_product_version_not_the_frameworks(tmp_path):
    from obsidian_share.core.version import PRODUCT_VERSION

    harness = Harness(tmp_path)
    with harness.client:
        result = harness.rpc(harness.token(), "initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}).json()["result"]
        assert result["serverInfo"]["version"] == PRODUCT_VERSION
