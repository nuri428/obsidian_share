"""Rate limits over real HTTP: the public site per client address, MCP per token and per address (stage 10)."""

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from obsidian_share.app import create_app
from obsidian_share.core.ratelimit import RateLimiter, RateLimits
from obsidian_share.vault.index import VaultIndex
from obsidian_share.vault.visibility import PublishRules
from obsidian_share.web.site import SiteSettings, StaticSiteProvider, VaultView
from tests.integration.test_mcp_server import Harness


class Clock:
    def __init__(self) -> None:
        self.now = 5000.0

    def __call__(self) -> float:
        return self.now


def public_client(tmp_path: Path, limits: RateLimits) -> TestClient:
    (tmp_path / "Home.md").write_text("---\npublish: true\n---\n# Home\nhello 한글\n", encoding="utf-8")
    index = VaultIndex.build(tmp_path, PublishRules())
    provider = StaticSiteProvider(vaults={"main": VaultView(slug="main", name="Main", index=index)}, default_slug="main", site=SiteSettings())
    return TestClient(create_app(provider, limits=limits))


def limits(clock: Clock, *, public=0, search=0, trusted=()) -> RateLimits:
    return RateLimits(
        public=RateLimiter(public, burst=3, clock=clock), search=RateLimiter(search, burst=3, clock=clock),
        mcp_read=RateLimiter(0), mcp_write=RateLimiter(0), mcp_ip=RateLimiter(0), trusted_proxies=tuple(trusted),
        public_rate=public, search_rate=search, mcp_read_rate=0, mcp_write_rate=0, mcp_ip_rate=0,
    )


# --- the public site -------------------------------------------------------------------------------------------
def test_search_is_limited_per_address_with_a_retry_after_and_pages_keep_their_own_budget(tmp_path):
    clock = Clock()
    client = public_client(tmp_path, limits(clock, public=600, search=60))
    codes = [client.get("/api/search", params={"q": "hello"}).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    limited = client.get("/api/search", params={"q": "hello"})
    assert limited.json() == {"detail": "Too Many Requests"} and int(limited.headers["retry-after"]) >= 1
    assert client.get("/n/Home").status_code == 200, "page views draw on a different bucket than search"


def test_pages_are_limited_too_and_a_wait_restores_access(tmp_path):
    clock = Clock()
    client = public_client(tmp_path, limits(clock, public=60, search=0))
    assert [client.get("/n/Home").status_code for _ in range(4)] == [200, 200, 200, 429]
    refused = client.get("/n/Home")
    assert refused.status_code == 429 and "text/plain" in refused.headers["content-type"]
    assert "<" not in refused.text, "the body never echoes markup"
    clock.now += int(refused.headers["retry-after"])
    assert client.get("/n/Home").status_code == 200


def test_static_files_health_checks_and_the_admin_area_are_not_counted(tmp_path):
    clock = Clock()
    client = public_client(tmp_path, limits(clock, public=60, search=60))
    for _ in range(20):
        assert client.get("/static/css/base.css").status_code == 200
        assert client.get("/healthz").status_code == 200
    assert client.get("/n/Home").status_code == 200, "none of that spent the page budget"


def test_each_address_has_its_own_budget_but_only_a_trusted_proxy_may_name_it(tmp_path):
    clock = Clock()
    behind_proxy = public_client(tmp_path, limits(clock, public=60, trusted=["testclient"]))
    for _ in range(3):
        behind_proxy.get("/n/Home", headers={"X-Forwarded-For": "198.51.100.1"})
    assert behind_proxy.get("/n/Home", headers={"X-Forwarded-For": "198.51.100.1"}).status_code == 429
    assert behind_proxy.get("/n/Home", headers={"X-Forwarded-For": "198.51.100.2"}).status_code == 200

    direct = public_client(tmp_path, limits(Clock(), public=60))  # no trusted proxy: the header is just text
    for i in range(3):
        direct.get("/n/Home", headers={"X-Forwarded-For": f"203.0.113.{i}"})
    assert direct.get("/n/Home", headers={"X-Forwarded-For": "203.0.113.200"}).status_code == 429, "spoofing does not buy a fresh budget"


def test_with_no_limits_configured_nothing_is_throttled(tmp_path):
    client = public_client(tmp_path, RateLimits.disabled())
    assert all(client.get("/n/Home").status_code == 200 for _ in range(50))


# --- MCP ------------------------------------------------------------------------------------------------------------
@pytest.fixture
def strict(tmp_path):
    # 1 per minute: the burst is still 3, but a slow machine cannot refill a token while the test is making its calls
    harness = Harness(tmp_path, rate_limit_mcp_read_per_minute=1, rate_limit_mcp_write_per_minute=1)
    with harness.client:
        yield harness


def test_reads_are_limited_per_token_and_the_agent_is_told_how_long_to_wait(strict):
    h = strict
    a = h.token(scopes=("read",), name="a")
    for _ in range(3):
        h.ok(a, "obsidian_list_vaults")
    message = h.fail(a, "obsidian_list_vaults")
    assert "Rate limit" in message and "seconds" in message and "obsidian_list_vaults" not in message
    assert h.ok(h.token(scopes=("read",), name="b"), "obsidian_list_vaults")["vaults"], "another token has its own budget"


def test_writes_have_a_smaller_separate_budget_and_a_limited_write_changes_nothing(strict):
    h = strict
    t = h.token(name="writer")
    for i in range(3):
        h.ok(t, "obsidian_create_note", path=f"n{i}.md", content="x")
    before = h.git("rev-parse", "HEAD")
    assert "Rate limit" in h.fail(t, "obsidian_create_note", path="n3.md", content="x")
    assert h.git("rev-parse", "HEAD") == before and not (h.work / "n3.md").exists()
    assert h.ok(t, "obsidian_list_vaults")["vaults"], "reads still work while writes are throttled"


def test_the_budget_is_per_token_not_per_owner(strict):
    h = strict
    first, second = h.token(scopes=("read",), name="one"), h.token(scopes=("read",), name="two")
    for _ in range(3):
        h.ok(first, "obsidian_vault_status")
    assert "Rate limit" in h.fail(first, "obsidian_vault_status")
    assert h.ok(second, "obsidian_vault_status")["slug"] == "main"


def test_a_flood_of_requests_from_one_address_is_stopped_before_it_touches_the_database(tmp_path):
    harness = Harness(tmp_path, rate_limit_mcp_ip_per_minute=12)  # burst 3
    with harness.client:
        codes = [harness.rpc("osk_" + "x" * 43, "tools/list").status_code for _ in range(6)]
        assert codes[:3] == [401, 401, 401] and codes[3:] == [429, 429, 429], codes
        limited = harness.rpc("osk_" + "x" * 43, "tools/list")
        assert int(limited.headers["retry-after"]) >= 1
        # a perfectly good token from the same address is held back as well: the cap is per address
        assert harness.rpc(harness.token(), "tools/list").status_code == 429


def test_every_limit_can_be_switched_off_with_zero(tmp_path):
    harness = Harness(tmp_path, rate_limit_mcp_read_per_minute=0, rate_limit_mcp_write_per_minute=0, rate_limit_mcp_ip_per_minute=0)
    with harness.client:
        t = harness.token(scopes=("read",))
        assert all(harness.ok(t, "obsidian_list_vaults") for _ in range(40))


def test_the_default_limits_leave_normal_use_untouched():
    from obsidian_share.core.config import AppSettings

    real = AppSettings(_env_file=None, secret_key="Zq8vN2mXk4Rj7TcYw1BhLp9DsGf3AeUo5VtKiHn6")
    assert real.rate_limit_public_per_minute >= 120 and real.rate_limit_search_per_minute >= 20
    assert real.rate_limit_mcp_read_per_minute >= 60 and real.rate_limit_mcp_write_per_minute >= 10
    assert real.rate_limit_mcp_ip_per_minute >= real.rate_limit_mcp_read_per_minute, "the address cap must not undercut one token"


def test_a_slow_trickle_of_requests_is_never_refused(tmp_path):
    harness = Harness(tmp_path, rate_limit_mcp_read_per_minute=600)  # 10 per second, burst 150
    with harness.client:
        t = harness.token(scopes=("read",))
        started = time.perf_counter()
        for _ in range(30):
            harness.ok(t, "obsidian_vault_status")
        assert time.perf_counter() - started < 30


def test_the_mcp_address_cap_follows_the_same_proxy_rules_as_the_website(tmp_path):
    (tmp_path / "a").mkdir()
    behind_proxy = Harness(tmp_path / "a", rate_limit_mcp_ip_per_minute=12, trusted_proxies="10.9.9.9", peer="10.9.9.9")  # burst 3
    with behind_proxy.client:
        for _ in range(3):
            behind_proxy.rpc("osk_" + "x" * 43, "tools/list", headers={"X-Forwarded-For": "198.51.100.1"})
        assert behind_proxy.rpc("osk_" + "x" * 43, "tools/list", headers={"X-Forwarded-For": "198.51.100.1"}).status_code == 429
        assert behind_proxy.rpc("osk_" + "x" * 43, "tools/list", headers={"X-Forwarded-For": "198.51.100.2"}).status_code == 401, (
            "a different real client behind the trusted proxy has its own budget"
        )


def test_a_client_cannot_mint_fresh_mcp_budgets_by_inventing_forwarding_headers(tmp_path):
    (tmp_path / "b").mkdir()
    direct = Harness(tmp_path / "b", rate_limit_mcp_ip_per_minute=12)  # no trusted proxy
    with direct.client:
        codes = [direct.rpc("osk_" + "x" * 43, "tools/list", headers={"X-Forwarded-For": f"203.0.113.{i}"}).status_code for i in range(6)]
        assert codes == [401, 401, 401, 429, 429, 429], codes
