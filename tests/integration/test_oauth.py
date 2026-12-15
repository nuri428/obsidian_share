"""OAuth 2.1 for MCP clients that cannot send a static Bearer token (ChatGPT): the whole dance over real HTTP.

Registration, authorize, the console's consent page, the token endpoint, and then the access token working on /mcp like
any other MCP token. The negative tests are the point: a stranger's redirect URI, PKCE downgrades, a replayed code, a
replayed refresh token, a write grant from an operator, a login page used as an open redirect.
"""

import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import ValidationError

from obsidian_share.core.config import AppSettings
from obsidian_share.db.models import AuditLog, OAuthGrant
from tests.integration.test_admin_vaults import ORIGIN, PW, Console
from tests.integration.test_mcp_server import Harness

CHATGPT = "https://chatgpt.com/connector_platform_oauth_redirect"
CALLBACK = "https://chatgpt.com/connector/oauth/abc123_-XYZ"
RESOURCE = f"{ORIGIN}/mcp"


@pytest.fixture
def h(tmp_path):
    harness = Harness(tmp_path, oauth_enabled=True)
    with harness.client:
        yield harness


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    return verifier, base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def register(h: Harness, redirect: str = CHATGPT, **extra) -> str:
    body = {
        "redirect_uris": [redirect], "client_name": "ChatGPT", "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"], "scope": "read write offline_access", **extra,
    }
    res = h.client.post("/register", json=body)
    assert res.status_code in (200, 201), res.text
    return res.json()["client_id"]


def authorize(h: Harness, client_id: str, challenge: str, *, redirect: str = CHATGPT, scope: str = "read write", method: str = "S256", **extra):
    params = {
        "response_type": "code", "client_id": client_id, "redirect_uri": redirect, "code_challenge": challenge,
        "code_challenge_method": method, "scope": scope, "state": "st-123", "resource": RESOURCE, **extra,
    }
    return h.client.get("/authorize", params=params, follow_redirects=False)


def consent_target(res) -> str:
    assert res.status_code in (302, 303, 307), (res.status_code, res.text)
    location = res.headers["location"]
    assert "/oauth/consent?request=" in location, location
    return location


def approve(h: Harness, location: str, *, scopes=("read",), vaults=("main",), client=None, decision="approve"):
    web = client or h.con.admin
    path = urlsplit(location).path + "?" + urlsplit(location).query
    page = web.get(path)
    assert page.status_code == 200, page.text
    request_id = parse_qs(urlsplit(location).query)["request"][0]
    return web.post(
        "/oauth/consent",
        data={"csrf_token": Console.token(page.text), "request_id": request_id, "decision": decision, "scopes": list(scopes), "vaults": list(vaults)},
        headers={"Origin": ORIGIN},
    )


def code_of(res, state="st-123") -> str:
    assert res.status_code == 303, res.text
    query = parse_qs(urlsplit(res.headers["location"]).query)
    assert query["state"] == [state] and query["iss"] == [ORIGIN + "/"], "RFC 9207: the same string as the metadata's issuer"
    return query["code"][0]


def exchange(h: Harness, client_id: str, code: str, verifier: str, redirect: str = CHATGPT):
    return h.client.post("/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": redirect, "client_id": client_id, "code_verifier": verifier,
    })


def refresh(h: Harness, client_id: str, token: str):
    return h.client.post("/token", data={"grant_type": "refresh_token", "refresh_token": token, "client_id": client_id})


def rejected(res) -> bool:
    """A token-endpoint refusal. FastMCP answers `invalid_grant` with 401 (the MCP spec's "invalid or expired tokens get
    401") where RFC 6749 says 400; what clients act on is the `error` field, so that is what is checked."""
    return res.status_code in (400, 401) and res.json().get("error") in {"invalid_grant", "invalid_request", "invalid_client", "invalid_scope"}


def full_flow(h: Harness, **kwargs):
    client_id = register(h)
    verifier, challenge = pkce()
    code = code_of(approve(h, consent_target(authorize(h, client_id, challenge)), **kwargs))
    res = exchange(h, client_id, code, verifier)
    assert res.status_code == 200, res.text
    return client_id, res.json()


# --- discovery ---------------------------------------------------------------------------------------------------
def test_the_discovery_documents_say_pkce_s256_dynamic_registration_and_where_the_resource_is(h):
    meta = h.client.get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"].rstrip("/") == ORIGIN
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert meta["registration_endpoint"].endswith("/register") and meta["token_endpoint"].endswith("/token")
    assert "authorization_code" in meta["grant_types_supported"] and "refresh_token" in meta["grant_types_supported"]
    assert "offline_access" in meta["scopes_supported"] and meta["token_endpoint_auth_methods_supported"] == ["none"]
    resource = h.client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert resource["resource"].rstrip("/") == RESOURCE and [s.rstrip("/") for s in resource["authorization_servers"]] == [ORIGIN]


def test_the_iss_in_the_authorization_response_is_exactly_the_issuer_of_the_metadata(h):
    issuer = h.client.get("/.well-known/oauth-authorization-server").json()["issuer"]
    client_id = register(h)
    allowed = parse_qs(urlsplit(approve(h, consent_target(authorize(h, client_id, pkce()[1]))).headers["location"]).query)["iss"]
    denied = parse_qs(urlsplit(approve(h, consent_target(authorize(h, client_id, pkce()[1])), decision="deny").headers["location"]).query)["iss"]
    assert allowed == [issuer] and denied == [issuer]


def test_an_unauthenticated_mcp_call_points_the_client_at_the_resource_metadata(h):
    res = h.rpc(None, "tools/list")
    assert res.status_code == 401
    assert "resource_metadata=" in res.headers["www-authenticate"] and "/.well-known/oauth-protected-resource" in res.headers["www-authenticate"]


def test_oauth_is_off_unless_it_is_switched_on(tmp_path):
    plain = Harness(tmp_path)
    with plain.client:
        assert plain.client.get("/.well-known/oauth-authorization-server").status_code == 404
        assert plain.client.post("/register", json={"redirect_uris": [CHATGPT]}).status_code in (404, 405)
        assert plain.client.get("/oauth/consent?request=x").status_code == 404
        assert plain.rpc(None, "tools/list").headers.get("www-authenticate", "").find("resource_metadata") < 0


# --- the happy path: the token is an ordinary MCP token --------------------------------------------------------------
def test_the_whole_flow_gives_a_token_that_works_on_mcp_within_the_scopes_and_vaults_consented_to(h):
    _, tokens = full_flow(h, scopes=("read",))
    assert tokens["token_type"] == "Bearer" and tokens["expires_in"] == 3600 and tokens["scope"] == "read"
    assert tokens["access_token"].startswith("osk_") and tokens["refresh_token"].startswith("osr_")
    status = h.ok(tokens["access_token"], "obsidian_vault_status")
    assert status["slug"] == "main"
    assert "no 'write' scope" in h.fail(tokens["access_token"], "obsidian_create_note", path="x.md", content="# x")
    listed = [t for t in h.con.state.tokens.list_tokens(None) if t.name == "OAuth · ChatGPT"]
    assert len(listed) == 1 and listed[0].scopes == ("read",) and listed[0].vaults == ("main",) and listed[0].expires_at is not None
    with h.con.state.sessions() as s:
        actions = {row.action for row in s.query(AuditLog)}
    assert {"oauth.consent_granted", "oauth.token_issued"} <= actions


def test_a_write_grant_lets_the_agent_write_and_a_connector_specific_callback_is_accepted(h):
    client_id = register(h, CALLBACK)
    verifier, challenge = pkce()
    code = code_of(approve(h, consent_target(authorize(h, client_id, challenge, redirect=CALLBACK)), scopes=("read", "write")))
    token = exchange(h, client_id, code, verifier, CALLBACK).json()["access_token"]
    assert h.ok(token, "obsidian_create_note", path="from-chatgpt.md", content="# hi\n")["created"] is True


# --- registration: only known redirect URIs --------------------------------------------------------------------------
@pytest.mark.parametrize("redirect", ["https://evil.example/cb", "https://chatgpt.com.evil.example/connector/oauth/x", "https://chatgpt.com/other",
                                       "http://chatgpt.com/connector_platform_oauth_redirect", "https://chatgpt.com/connector/oauth/a/b"])
def test_registration_refuses_redirect_uris_that_are_not_on_the_allowlist(h, redirect):
    res = h.client.post("/register", json={"redirect_uris": [redirect], "client_name": "x", "token_endpoint_auth_method": "none"})
    assert res.status_code == 400 and res.json()["error"] == "invalid_redirect_uri", res.text


def test_registration_refuses_a_confidential_client_and_the_extra_allowlist_is_honoured(tmp_path):
    harness = Harness(tmp_path, oauth_enabled=True, oauth_extra_redirect_uris="https://tool.example/cb,http://localhost:6274/cb")
    with harness.client:
        assert harness.client.post("/register", json={"redirect_uris": [CHATGPT], "token_endpoint_auth_method": "client_secret_post"}).status_code == 400
        for uri in ("https://tool.example/cb", "http://localhost:6274/cb"):
            assert harness.client.post("/register", json={"redirect_uris": [uri], "client_name": "tool", "token_endpoint_auth_method": "none"}).status_code in (200, 201)
        assert harness.client.post("/register", json={"redirect_uris": ["https://tool.example/other"], "token_endpoint_auth_method": "none"}).status_code == 400


# --- authorize and PKCE ----------------------------------------------------------------------------------------------
def test_authorize_needs_s256_pkce_a_registered_redirect_and_the_right_resource(h):
    client_id = register(h)
    _, challenge = pkce()
    assert "/oauth/consent" not in authorize(h, client_id, challenge, method="plain").headers.get("location", ""), "plain PKCE is refused"
    assert "/oauth/consent" not in authorize(h, client_id, challenge, redirect="https://evil.example/cb").headers.get("location", "")
    refused = authorize(h, client_id, challenge, resource="https://other.example/mcp")
    assert "/oauth/consent" not in refused.headers.get("location", "") and ("error=" in refused.headers.get("location", "") or refused.status_code == 400)
    no_pkce = h.client.get("/authorize", params={"response_type": "code", "client_id": client_id, "redirect_uri": CHATGPT, "state": "s"}, follow_redirects=False)
    assert "/oauth/consent" not in no_pkce.headers.get("location", "")


def test_a_wrong_pkce_verifier_fails_and_burns_the_code_and_a_code_works_once(h):
    client_id = register(h)
    verifier, challenge = pkce()
    code = code_of(approve(h, consent_target(authorize(h, client_id, challenge))))
    bad = exchange(h, client_id, code, "x" * 50)
    assert rejected(bad) and bad.json()["error"] == "invalid_grant"
    assert rejected(exchange(h, client_id, code, verifier)), "the code was burned by the failed attempt"
    code2 = code_of(approve(h, consent_target(authorize(h, client_id, challenge))))
    assert exchange(h, client_id, code2, verifier).status_code == 200
    assert rejected(exchange(h, client_id, code2, verifier)), "single use"


def test_a_code_cannot_be_redeemed_by_another_client_or_for_another_redirect(h):
    first, second = register(h), register(h, CALLBACK)
    verifier, challenge = pkce()
    code = code_of(approve(h, consent_target(authorize(h, first, challenge))))
    assert rejected(exchange(h, second, code, verifier, CALLBACK))
    code = code_of(approve(h, consent_target(authorize(h, first, challenge))))
    assert rejected(exchange(h, first, code, verifier, CALLBACK))


# --- consent: who may approve, what they may give ---------------------------------------------------------------------
def test_the_consent_page_needs_a_console_login_and_the_login_returns_to_it_but_never_elsewhere(h):
    location = consent_target(authorize(h, register(h), pkce()[1]))
    path = urlsplit(location).path + "?" + urlsplit(location).query
    anon = h.con.client()
    res = anon.get(path)
    assert res.status_code == 303 and res.headers["location"].startswith("/admin/login?next=")
    login = anon.get(res.headers["location"])
    assert 'name="next"' in login.text
    done = anon.post("/admin/login", data={"csrf_token": Console.token(login.text), "username": "root", "password": PW, "next": path}, headers={"Origin": ORIGIN})
    assert done.status_code == 303 and done.headers["location"] == path
    other = h.con.client()
    page = other.get("/admin/login")
    for evil in ("https://evil.example/", "//evil.example/x", "/admin/users", "/oauth/consent?request=a&x=https://evil.example"):
        res = other.post("/admin/login", data={"csrf_token": Console.token(page.text), "username": "root", "password": PW, "next": evil}, headers={"Origin": ORIGIN})
        assert res.status_code == 303 and res.headers["location"] == "/admin/", evil
        other = h.con.client()
        page = other.get("/admin/login")


def test_consent_is_csrf_protected_origin_checked_and_a_request_is_handled_once(h):
    location = consent_target(authorize(h, register(h), pkce()[1]))
    path = urlsplit(location).path + "?" + urlsplit(location).query
    request_id = parse_qs(urlsplit(location).query)["request"][0]
    page = h.con.admin.get(path)
    good = {"csrf_token": Console.token(page.text), "request_id": request_id, "decision": "approve", "scopes": ["read"], "vaults": ["main"]}
    assert h.con.admin.post("/oauth/consent", data={**good, "csrf_token": "nope"}, headers={"Origin": ORIGIN}).status_code == 403
    assert h.con.admin.post("/oauth/consent", data=good, headers={"Origin": "https://evil.example"}).status_code == 403
    assert h.con.admin.post("/oauth/consent", data=good, headers={"Origin": ORIGIN}).status_code == 303
    again = h.con.admin.post("/oauth/consent", data=good, headers={"Origin": ORIGIN})
    assert again.status_code in (400, 410), "a second click does not mint a second code"


def test_consent_needs_a_scope_and_a_vault_and_only_what_was_requested(h):
    client_id = register(h)
    location = consent_target(authorize(h, client_id, pkce()[1], scope="read"))
    assert approve(h, location, scopes=()).status_code == 400
    assert approve(h, location, vaults=()).status_code == 400
    assert approve(h, location, vaults=("nope",)).status_code == 400
    assert approve(h, location, scopes=("write",)).status_code == 400, "write was not requested"
    assert approve(h, location, scopes=("read",)).status_code == 303


def test_an_operator_cannot_give_a_client_write_access_but_can_give_read(h):
    ops = h.con.operator()
    location = consent_target(authorize(h, register(h), pkce()[1]))
    res = approve(h, location, scopes=("read", "write"), client=ops)
    assert res.status_code == 400 and "관리자" in res.text
    assert approve(h, location, scopes=("read",), client=ops).status_code == 303


def test_a_flood_of_authorize_requests_pushes_out_the_oldest_waiting_request_but_never_blocks_a_new_one(h, monkeypatch):
    monkeypatch.setattr("obsidian_share.mcp.oauth.MAX_PENDING", 3)
    client_id = register(h)
    locations = [consent_target(authorize(h, client_id, pkce()[1])) for _ in range(5)]
    first = h.con.admin.get(urlsplit(locations[0]).path + "?" + urlsplit(locations[0]).query)
    assert first.status_code == 410, "the oldest request was pushed out"
    assert approve(h, locations[-1]).status_code == 303, "the newest request still works"


def test_the_consent_page_warns_to_approve_only_what_you_started_and_escapes_the_client_name(h):
    client_id = register(h, client_name="<script>alert(1)</script>")
    page = h.con.admin.get(urlsplit(consent_target(authorize(h, client_id, pkce()[1]))).path + "?" + urlsplit(consent_target(authorize(h, client_id, pkce()[1]))).query)
    assert "방금 직접 연결을 시작한 경우에만 승인하세요" in page.text
    assert "<script>alert(1)</script>" not in page.text and "&lt;script&gt;" in page.text


def test_denying_sends_access_denied_with_the_state_and_mints_nothing(h):
    client_id = register(h)
    res = approve(h, consent_target(authorize(h, client_id, pkce()[1])), decision="deny")
    query = parse_qs(urlsplit(res.headers["location"]).query)
    assert res.status_code == 303 and query["error"] == ["access_denied"] and query["state"] == ["st-123"] and "code" not in query
    assert not [t for t in h.con.state.tokens.list_tokens(None) if t.name.startswith("OAuth")]


# --- refresh tokens: rotation, replay, revocation ---------------------------------------------------------------------
def test_a_refresh_rotates_the_token_and_the_old_access_token_stops_working(h):
    client_id, first = full_flow(h, scopes=("read", "write"))
    res = refresh(h, client_id, first["refresh_token"])
    assert res.status_code == 200, res.text
    second = res.json()
    assert second["refresh_token"] != first["refresh_token"] and second["access_token"] != first["access_token"]
    assert h.ok(second["access_token"], "obsidian_vault_status")["slug"] == "main"
    assert h.rpc(first["access_token"], "tools/list").status_code == 401, "the replaced access token ends at once"
    with h.con.state.sessions() as s:
        assert s.query(OAuthGrant).count() == 1, "one consent is one grant, however often it refreshes"


def test_replaying_a_rotated_refresh_token_revokes_the_whole_grant(h):
    client_id, first = full_flow(h)
    second = refresh(h, client_id, first["refresh_token"]).json()
    assert rejected(refresh(h, client_id, first["refresh_token"]))
    assert rejected(refresh(h, client_id, second["refresh_token"])), "the grant died with the replay"
    assert h.rpc(second["access_token"], "tools/list").status_code == 401


def test_revoking_the_access_token_in_the_console_also_ends_the_refresh(h):
    client_id, tokens = full_flow(h)
    (view,) = [t for t in h.con.state.tokens.list_tokens(None) if t.name.startswith("OAuth")]
    assert h.con.state.tokens.revoke(view.id, by_user_id=h.root_id, is_admin=True)
    assert h.rpc(tokens["access_token"], "tools/list").status_code == 401
    assert rejected(refresh(h, client_id, tokens["refresh_token"]))


def test_a_refresh_token_belongs_to_its_client_and_cannot_widen_the_scope(h):
    client_id, tokens = full_flow(h, scopes=("read",))
    other = register(h, CALLBACK)
    assert rejected(refresh(h, other, tokens["refresh_token"]))
    wide = h.client.post("/token", data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id, "scope": "read write"})
    assert rejected(wide) or wide.json().get("scope") == "read", "a refresh never widens the scope"


def test_the_static_bearer_tokens_keep_working_beside_oauth(h):
    assert h.ok(h.token(), "obsidian_vault_status")["slug"] == "main"


# --- configuration ---------------------------------------------------------------------------------------------------
def test_the_consent_origin_must_be_one_the_console_trusts_and_redirects_must_be_https_or_loopback():
    base = {"_env_file": None, "secret_key": "Zq8vN2mXk4Rj7TcYw1BhLp9DsGf3AeUo5VtKiHn6", "base_url": "https://box.ts.net"}
    ok = AppSettings(**base, extra_origins="https://box.ts.net:8443", oauth_consent_origin="https://box.ts.net:8443/")
    assert ok.oauth_consent_base == "https://box.ts.net:8443" and AppSettings(**base).oauth_consent_base == "https://box.ts.net"
    with pytest.raises(ValidationError, match="OAUTH_CONSENT_ORIGIN"):
        AppSettings(**base, oauth_consent_origin="https://elsewhere.example")
    with pytest.raises(ValidationError, match="OAUTH_EXTRA_REDIRECT_URIS"):
        AppSettings(**base, oauth_extra_redirect_uris="http://tool.example/cb")
