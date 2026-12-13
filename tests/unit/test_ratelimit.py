"""The token-bucket limiter behind the public site and the MCP endpoint (stage 10)."""

import threading

import pytest

from obsidian_share.core.config import AppSettings
from obsidian_share.core.ratelimit import RateLimiter, RateLimits, burst_for

KEY = "Zq8vN2mXk4Rj7TcYw1BhLp9DsGf3AeUo5VtKiHn6"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


def test_a_burst_is_allowed_then_refused_with_an_honest_retry_time(clock):
    limiter = RateLimiter(60, burst=3, clock=clock)  # one token per second
    assert [limiter.acquire("a") for _ in range(3)] == [0.0, 0.0, 0.0]
    wait = limiter.acquire("a")
    assert 0.99 < wait <= 1.0, wait


def test_tokens_refill_over_time_but_never_beyond_the_burst(clock):
    limiter = RateLimiter(60, burst=3, clock=clock)
    for _ in range(3):
        limiter.acquire("a")
    assert limiter.acquire("a") > 0
    clock.now += 2.0
    assert limiter.acquire("a") == 0.0 and limiter.acquire("a") == 0.0 and limiter.acquire("a") > 0, "2 s = 2 tokens"
    clock.now += 3600
    assert [limiter.acquire("a") for _ in range(4)][-1] > 0, "an hour of idling still only banks the burst"


def test_keys_do_not_share_a_bucket(clock):
    limiter = RateLimiter(60, burst=2, clock=clock)
    for _ in range(2):
        limiter.acquire("noisy")
    assert limiter.acquire("noisy") > 0
    assert limiter.acquire("quiet") == 0.0


def test_a_cost_larger_than_one_drains_faster_and_a_refused_call_takes_nothing(clock):
    limiter = RateLimiter(60, burst=5, clock=clock)
    assert limiter.acquire("a", cost=4) == 0.0
    wait = limiter.acquire("a", cost=4)
    assert wait > 0
    clock.now += wait
    assert limiter.acquire("a", cost=4) == 0.0, "waiting exactly the advertised time is enough"


def test_zero_or_negative_rates_disable_the_limiter(clock):
    for rate in (0, -5):
        limiter = RateLimiter(rate, clock=clock)
        assert limiter.enabled is False
        assert all(limiter.acquire("a") == 0.0 for _ in range(10_000))


def test_the_number_of_tracked_keys_is_bounded(clock):
    limiter = RateLimiter(60, burst=1, clock=clock, max_keys=100)
    for i in range(5_000):
        limiter.acquire(f"ip-{i}")
    assert limiter.tracked_keys <= 100
    assert limiter.acquire("ip-4999") > 0, "a recent key keeps its (empty) bucket"


def test_concurrent_callers_cannot_exceed_the_burst(clock):
    limiter = RateLimiter(60, burst=50, clock=clock)
    allowed = []
    barrier = threading.Barrier(16)

    def hammer() -> None:
        barrier.wait()
        allowed.extend(limiter.acquire("k") == 0.0 for _ in range(20))

    threads = [threading.Thread(target=hammer) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert sum(allowed) == 50, f"{sum(allowed)} of {len(allowed)} calls passed a burst of 50"


def test_the_default_burst_scales_with_the_rate():
    assert burst_for(12) == 3 and burst_for(60) == 15 and burst_for(600) == 150 and burst_for(1) == 3


def test_limits_come_from_the_settings_and_zero_turns_each_off(clock):
    defaults = RateLimits.from_settings(AppSettings(_env_file=None, secret_key=KEY), clock=clock)
    assert defaults.public.enabled and defaults.search.enabled and defaults.mcp_read.enabled
    assert defaults.mcp_write.enabled and defaults.mcp_ip.enabled
    assert defaults.search_rate < defaults.public_rate and defaults.mcp_write_rate < defaults.mcp_read_rate
    off = RateLimits.from_settings(
        AppSettings(_env_file=None, secret_key=KEY, rate_limit_public_per_minute=0, rate_limit_search_per_minute=0,
                    rate_limit_mcp_read_per_minute=0, rate_limit_mcp_write_per_minute=0, rate_limit_mcp_ip_per_minute=0),
        clock=clock,
    )
    assert not any(l.enabled for l in (off.public, off.search, off.mcp_read, off.mcp_write, off.mcp_ip))
    assert RateLimits.disabled().public.enabled is False


def test_trusted_proxies_are_carried_into_the_limits():
    limits = RateLimits.from_settings(AppSettings(_env_file=None, secret_key=KEY, trusted_proxies="172.30.0.2, 10.0.0.0/8"))
    assert limits.trusted_proxies == ("172.30.0.2", "10.0.0.0/8")


def test_negative_limits_are_rejected_at_startup():
    with pytest.raises(ValueError):
        AppSettings(_env_file=None, secret_key=KEY, rate_limit_public_per_minute=-1)
