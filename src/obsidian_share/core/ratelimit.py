"""In-memory token-bucket rate limiting.

The service runs as ONE process (the index and the sync loops live in it), so a bucket per key in memory
is exact and needs no shared store. Memory is bounded: at most ``max_keys`` buckets are kept, the least
recently used one is dropped first. A limit of ``0`` (or less) switches that limiter off.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from obsidian_share.core.config import AppSettings

MIN_BURST = 3
DEFAULT_MAX_KEYS = 10_000


def burst_for(per_minute: float) -> int:
    """How many calls may arrive at once: a quarter of a minute's allowance, never fewer than three."""
    return max(MIN_BURST, int(per_minute // 4))


class RateLimiter:
    def __init__(
        self,
        per_minute: float,
        burst: int | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = DEFAULT_MAX_KEYS,
    ) -> None:
        self.per_minute = per_minute
        self.enabled = per_minute > 0
        self._rate = per_minute / 60.0 if self.enabled else 0.0
        self.burst = float(burst if burst is not None else burst_for(per_minute))
        self._clock = clock
        self._max_keys = max(1, max_keys)
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()  # key -> (tokens, updated)

    @property
    def tracked_keys(self) -> int:
        with self._lock:
            return len(self._buckets)

    def acquire(self, key: str, cost: float = 1.0) -> float:
        """0.0 when the call may proceed (the cost is taken), else the seconds to wait before it could.
        A refused call takes nothing, so honest retries are not punished twice."""
        if not self.enabled or cost <= 0:
            return 0.0
        cost = min(cost, self.burst)  # more than the burst could never be served
        with self._lock:
            now = self._clock()
            stored = self._buckets.get(key)
            if stored is None:
                tokens = self.burst
            else:
                tokens = min(self.burst, stored[0] + max(0.0, now - stored[1]) * self._rate)
            allowed = tokens >= cost - 1e-9
            self._buckets[key] = (tokens - cost if allowed else tokens, now)
            self._buckets.move_to_end(key)
            while len(self._buckets) > self._max_keys:
                self._buckets.popitem(last=False)
            return 0.0 if allowed else (cost - tokens) / self._rate


@dataclass(frozen=True)
class RateLimits:
    """Every limiter the application uses, built once from the settings."""

    public: RateLimiter  # page views and the graph API, per client address
    search: RateLimiter  # /api/search, per client address (it scans the whole vault)
    mcp_read: RateLimiter  # per token
    mcp_write: RateLimiter  # per token (every write is a git commit)
    mcp_ip: RateLimiter  # every /mcp request, per client address, before any authentication
    trusted_proxies: tuple[str, ...] = ()
    public_rate: int = 0
    search_rate: int = 0
    mcp_read_rate: int = 0
    mcp_write_rate: int = 0
    mcp_ip_rate: int = 0

    @classmethod
    def from_settings(cls, settings: AppSettings, *, clock: Callable[[], float] = time.monotonic) -> RateLimits:
        proxies = tuple(part.strip() for part in settings.trusted_proxies.split(",") if part.strip())

        def make(rate: int) -> RateLimiter:
            return RateLimiter(rate, clock=clock)

        return cls(
            public=make(settings.rate_limit_public_per_minute), search=make(settings.rate_limit_search_per_minute),
            mcp_read=make(settings.rate_limit_mcp_read_per_minute), mcp_write=make(settings.rate_limit_mcp_write_per_minute),
            mcp_ip=make(settings.rate_limit_mcp_ip_per_minute), trusted_proxies=proxies,
            public_rate=settings.rate_limit_public_per_minute, search_rate=settings.rate_limit_search_per_minute,
            mcp_read_rate=settings.rate_limit_mcp_read_per_minute, mcp_write_rate=settings.rate_limit_mcp_write_per_minute,
            mcp_ip_rate=settings.rate_limit_mcp_ip_per_minute,
        )

    @classmethod
    def disabled(cls) -> RateLimits:
        off = RateLimiter(0)
        return cls(public=off, search=off, mcp_read=off, mcp_write=off, mcp_ip=off)
