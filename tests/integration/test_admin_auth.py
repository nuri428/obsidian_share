"""Admin authentication over HTTP: setup, login, sessions, CSRF, origin checks (stage 5b)."""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from obsidian_share.admin.state import AdminState
from obsidian_share.app import create_app
from obsidian_share.core.config import AppSettings
from obsidian_share.db.migrate import upgrade
from obsidian_share.web.site import SiteSettings, StaticSiteProvider

PW = "correct horse battery staple"
KEY = "Zq8vN2mXk4Rj7TcYw1BhLp9DsGf3AeUo5VtKiHn6"
TOKEN = "setup-token-0123456789abcdef"
ORIGIN = "http://localhost:8000"


def build(tmp_path: Path, peer: str = "testclient", **overrides) -> tuple[TestClient, AdminState]:
    settings = AppSettings(_env_file=None, secret_key=KEY, data_dir=tmp_path, setup_token=TOKEN, **overrides)
    upgrade(settings.db_url)
    state = AdminState.create(settings, site=SiteSettings)
    provider = StaticSiteProvider(vaults={}, default_slug="main", site=SiteSettings())
    client = TestClient(create_app(provider, admin=state), base_url=settings.base_url, follow_redirects=False, client=(peer, 50000))
    return client, state


@pytest.fixture
def client(tmp_path) -> TestClient:
    return build(tmp_path)[0]


def csrf_of(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "page has no csrf_token field"
    return match.group(1)


def post(client: TestClient, path: str, data: dict, *, origin: str | None = ORIGIN, **kw):
    headers = {"Origin": origin} if origin else {}
    return client.post(path, data=data, headers=headers, **kw)


def do_setup(client: TestClient, username="nuri", password=PW, token=TOKEN):
    page = client.get("/admin/setup")
    return post(client, "/admin/setup", {"csrf_token": csrf_of(page.text), "setup_token": token, "username": username, "password": password, "confirm": password})


def do_login(client: TestClient, username="nuri", password=PW, **kw):
    page = client.get("/admin/login")
    return post(client, "/admin/login", {"csrf_token": csrf_of(page.text), "username": username, "password": password}, **kw)


@pytest.fixture
def admin(client) -> TestClient:
    assert do_setup(client).status_code == 303
    assert do_login(client).status_code == 303
    return client


# --- routing -------------------------------------------------------------------------------------
def test_anonymous_visitors_are_sent_to_setup_first_then_login(tmp_path):
    client, _ = build(tmp_path)
    first = client.get("/admin/")
    assert first.status_code == 303 and first.headers["location"] == "/admin/setup"
    do_setup(client)
    again = client.get("/admin/")
    assert again.status_code == 303 and again.headers["location"] == "/admin/login"


def test_admin_pages_are_not_cacheable_or_indexable_and_keep_the_security_headers(client):
    for path in ("/admin/login", "/admin/setup"):
        res = client.get(path)
        assert res.headers["cache-control"] == "no-store"
        assert "noindex" in res.headers["x-robots-tag"]
        assert res.headers["x-frame-options"] == "DENY" and "frame-ancestors 'none'" in res.headers["content-security-policy"]


def test_the_public_site_is_unaffected_by_the_admin_mount(client):
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/nothing-here").status_code == 404


# --- setup ------------------------------------------------------------------------------------------
def test_setup_is_a_404_when_no_token_is_configured(tmp_path):
    settings = AppSettings(_env_file=None, secret_key=KEY, data_dir=tmp_path)
    upgrade(settings.db_url)
    app = create_app(StaticSiteProvider(vaults={}, default_slug="main"), admin=AdminState.create(settings, site=SiteSettings))
    client = TestClient(app, base_url=settings.base_url, follow_redirects=False)
    assert client.get("/admin/setup").status_code == 404
    assert post(client, "/admin/setup", {"setup_token": "", "username": "x", "password": PW, "confirm": PW, "csrf_token": "x"}).status_code == 404


def test_setup_creates_the_first_admin_and_then_disappears(client):
    assert do_setup(client).status_code == 303
    assert client.get("/admin/setup").status_code == 404
    assert post(client, "/admin/setup", {"setup_token": TOKEN, "username": "evil", "password": PW, "confirm": PW, "csrf_token": "x"}).status_code == 404


def test_setup_rejects_a_wrong_token_without_creating_anyone(client):
    res = do_setup(client, token="not-the-token")
    assert res.status_code == 403 and "설정 토큰" in res.text
    assert client.get("/admin/setup").status_code == 200, "still open: nobody was created"


@pytest.mark.parametrize("password", ["short", "password1234"])
def test_setup_enforces_the_password_policy_and_confirmation(client, password):
    res = do_setup(client, password=password)
    assert res.status_code == 400
    page = client.get("/admin/setup")
    mismatch = post(client, "/admin/setup", {"csrf_token": csrf_of(page.text), "setup_token": TOKEN, "username": "nuri", "password": PW, "confirm": PW + "x"})
    assert mismatch.status_code == 400 and "일치" in mismatch.text


def test_setup_token_guessing_is_throttled(client):
    for _ in range(12):
        do_setup(client, token="guess-guess-guess")
    assert do_setup(client).status_code == 429, "even the right token is refused while locked"


# --- login ----------------------------------------------------------------------------------------------
def test_login_sets_a_hardened_cookie_and_the_dashboard_opens(client):
    do_setup(client)
    res = do_login(client)
    assert res.status_code == 303 and res.headers["location"] == "/admin/"
    cookie = res.headers["set-cookie"]
    assert cookie.startswith("session=") and "HttpOnly" in cookie and "SameSite=lax" in cookie and "Path=/" in cookie
    assert "Secure" not in cookie  # plain http://localhost in this test
    value = cookie.split("session=")[1].split(";")[0]
    assert len(value) >= 40
    dash = client.get("/admin/")
    assert dash.status_code == 200 and "nuri" in dash.text.lower()


def test_https_cookie_attributes(tmp_path):
    settings_client, _state = build(tmp_path, base_url="https://vault.example.com")
    client = TestClient(settings_client.app, base_url="https://vault.example.com", follow_redirects=False)
    origin = "https://vault.example.com"
    page = client.get("/admin/setup")
    created = post(client, "/admin/setup", {"csrf_token": csrf_of(page.text), "setup_token": TOKEN, "username": "nuri", "password": PW, "confirm": PW}, origin=origin)
    assert created.status_code == 303
    page = client.get("/admin/login")
    res = post(client, "/admin/login", {"csrf_token": csrf_of(page.text), "username": "nuri", "password": PW}, origin=origin)
    cookie = res.headers["set-cookie"]
    assert cookie.startswith("__Host-session=") and "Secure" in cookie and "HttpOnly" in cookie and "Domain" not in cookie


def test_wrong_password_and_unknown_user_get_the_same_response(client):
    do_setup(client)
    wrong, ghost = do_login(client, password="wrong password entirely"), do_login(client, username="ghost")
    assert wrong.status_code == ghost.status_code == 401
    normalise = lambda body: re.sub(r'value="[^"]+"', 'value=""', body)
    assert normalise(wrong.text).replace("nuri", "").replace("ghost", "") == normalise(ghost.text).replace("nuri", "").replace("ghost", "")
    assert "set-cookie" not in wrong.headers


def test_login_is_throttled_per_user_and_ip_without_changing_the_message(client):
    do_setup(client)
    for _ in range(5):
        do_login(client, password="wrong password entirely")
    locked = do_login(client)
    assert locked.status_code == 401 and "set-cookie" not in locked.headers


def test_forwarded_for_cannot_dodge_the_lock_unless_the_proxy_is_trusted(client):
    do_setup(client)
    for _ in range(5):
        do_login(client, password="wrong password entirely")
    page = client.get("/admin/login")
    spoofed = client.post("/admin/login", data={"csrf_token": csrf_of(page.text), "username": "nuri", "password": PW}, headers={"Origin": ORIGIN, "X-Forwarded-For": "203.0.113.200"})
    assert spoofed.status_code == 401, "an untrusted peer cannot choose its own address"


def test_trusted_proxy_forwarding_separates_clients(tmp_path):
    client, _ = build(tmp_path, peer="10.9.9.9", trusted_proxies="10.9.9.9,127.0.0.1")
    do_setup(client)

    def attempt(password: str, ip: str):
        page = client.get("/admin/login")
        return client.post("/admin/login", data={"csrf_token": csrf_of(page.text), "username": "nuri", "password": password}, headers={"Origin": ORIGIN, "X-Forwarded-For": ip})

    for _ in range(5):
        attempt("wrong password entirely", "203.0.113.66")
    assert attempt(PW, "203.0.113.66").status_code == 401
    assert attempt(PW, "198.51.100.7").status_code == 303


def test_login_requires_a_valid_csrf_token_and_a_matching_origin(client):
    do_setup(client)
    page = client.get("/admin/login")
    token = csrf_of(page.text)
    data = {"csrf_token": token, "username": "nuri", "password": PW}
    assert post(client, "/admin/login", {**data, "csrf_token": "forged"}).status_code == 403
    assert post(client, "/admin/login", {**data, "csrf_token": ""}).status_code == 403
    assert post(client, "/admin/login", data, origin="https://evil.example.com").status_code == 403
    assert post(client, "/admin/login", data, origin=None).status_code == 403
    assert client.post("/admin/login", data=data, headers={"Referer": ORIGIN + "/admin/login"}).status_code == 303


def test_an_already_authenticated_visitor_is_forwarded_from_login(admin):
    res = admin.get("/admin/login")
    assert res.status_code == 303 and res.headers["location"] == "/admin/"


# --- session use and logout ---------------------------------------------------------------------------------
def test_logout_needs_csrf_and_really_ends_the_session(admin):
    dash = admin.get("/admin/")
    token = csrf_of(dash.text)
    assert post(admin, "/admin/logout", {"csrf_token": "forged"}).status_code == 403
    assert admin.get("/admin/").status_code == 200, "a forged logout must not log the admin out"
    stale = admin.cookies.get("session")
    done = post(admin, "/admin/logout", {"csrf_token": token})
    assert done.status_code == 303 and done.headers["location"] == "/admin/login"
    assert "session=" in done.headers["set-cookie"] and "Max-Age=0" in done.headers["set-cookie"]
    admin.cookies.set("session", stale)  # replaying the old cookie must not work
    assert admin.get("/admin/").status_code == 303


def test_a_garbage_session_cookie_is_just_anonymous(client):
    do_setup(client)
    client.cookies.set("session", "../../not-a-session")
    assert client.get("/admin/").status_code == 303


def test_get_requests_never_change_state(admin):
    for path, expected in {"/admin/logout": 405, "/admin/setup": 404}.items():
        assert admin.get(path).status_code == expected, path
    assert admin.get("/admin/").status_code == 200


# --- account ------------------------------------------------------------------------------------------------------
def test_password_change_through_the_account_page(admin):
    page = admin.get("/admin/account")
    assert page.status_code == 200
    token = csrf_of(page.text)
    bad = post(admin, "/admin/account/password", {"csrf_token": token, "current": "not my password", "new": "another long passphrase!", "confirm": "another long passphrase!"})
    assert bad.status_code == 400
    weak = post(admin, "/admin/account/password", {"csrf_token": token, "current": PW, "new": "short", "confirm": "short"})
    assert weak.status_code == 400
    ok = post(admin, "/admin/account/password", {"csrf_token": token, "current": PW, "new": "another long passphrase!", "confirm": "another long passphrase!"})
    assert ok.status_code == 303 and admin.get("/admin/").status_code == 200, "the current session survives"
    fresh = TestClient(admin.app, base_url=ORIGIN, follow_redirects=False)
    assert do_login(fresh).status_code == 401
    assert do_login(fresh, password="another long passphrase!").status_code == 303


# --- audit -------------------------------------------------------------------------------------------------------------
def test_security_events_are_audited_without_secrets(tmp_path):
    client, state = build(tmp_path)
    do_setup(client)
    do_login(client, password="wrong password entirely")
    do_login(client)
    from sqlalchemy import select

    from obsidian_share.db.models import AuditLog

    with state.sessions() as s:
        rows = list(s.scalars(select(AuditLog).order_by(AuditLog.id)))
    actions = [r.action for r in rows]
    assert actions[:3] == ["setup.admin_created", "auth.login_failed", "auth.login"]
    blob = " ".join(f"{r.actor} {r.target} {r.detail}" for r in rows)
    assert PW not in blob and "wrong password entirely" not in blob and TOKEN not in blob
    assert all(r.ip for r in rows)


def test_without_an_origin_header_only_a_same_origin_referer_is_accepted(client):
    do_setup(client)
    token = csrf_of(client.get("/admin/login").text)
    data = {"csrf_token": token, "username": "nuri", "password": PW}
    for referer in [
        "https://evil.example.com/admin/login",       # another site
        ORIGIN + ".evil.example.com/admin/login",      # look-alike: our origin as a PREFIX of a foreign host
        ORIGIN + "@evil.example.com/",                 # userinfo trick
        "http://localhost:8001/admin/login",           # same host, other port
        "",                                            # empty
    ]:
        res = client.post("/admin/login", data=data, headers={"Referer": referer})
        assert res.status_code == 403, referer
    assert client.post("/admin/login", data=data, headers={"Referer": ORIGIN + "/"}).status_code == 303
    assert client.post("/admin/login", data=data, headers={"Referer": ORIGIN}).status_code == 303


def test_a_present_origin_wins_over_a_friendly_referer(client):
    do_setup(client)
    data = {"csrf_token": csrf_of(client.get("/admin/login").text), "username": "nuri", "password": PW}
    res = client.post("/admin/login", data=data, headers={"Origin": "https://evil.example.com", "Referer": ORIGIN + "/admin/login"})
    assert res.status_code == 403


def test_a_loopback_alias_of_the_base_url_is_an_allowed_origin_and_a_stranger_gets_a_message_naming_the_expectation(tmp_path):
    client, _ = build(tmp_path)  # BASE_URL defaults to http://localhost:8000
    page = client.get("/admin/login")
    form = {"csrf_token": csrf_of(page.text), "username": "nobody", "password": "x" * 12}
    alias = client.post("/admin/login", data=form, headers={"Origin": "http://127.0.0.1:8000"})
    assert alias.status_code != 403, "the address a laptop user types is accepted"
    stranger = client.post("/admin/login", data=form, headers={"Origin": "https://evil.example"})
    assert stranger.status_code == 403
    assert "http://localhost:8000" in stranger.text and "evil.example" in stranger.text and "BASE_URL" in stranger.text


def test_a_browser_gets_an_error_page_and_a_program_gets_json_for_a_refused_console_request(tmp_path):
    client, _ = build(tmp_path)
    page = client.get("/admin/login")
    form = {"csrf_token": csrf_of(page.text), "username": "nobody", "password": "x" * 12}
    browser = client.post("/admin/login", data=form, headers={"Origin": "https://evil.example", "Accept": "text/html,application/xhtml+xml"})
    assert browser.status_code == 403 and browser.headers["content-type"].startswith("text/html")
    assert "요청을 처리하지 못했습니다 (403)" in browser.text and "BASE_URL" in browser.text and '"detail"' not in browser.text
    program = client.post("/admin/login", data=form, headers={"Origin": "https://evil.example"})
    assert program.status_code == 403 and "BASE_URL" in program.json()["detail"]
