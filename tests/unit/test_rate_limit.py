"""Unit tests for the in-process token-bucket rate limiter."""

from __future__ import annotations

import pytest

from backend.core.rate_limit import TokenBucketLimiter, get_limiter, reset_limiters


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_allows_burst_then_blocks_with_retry_after() -> None:
    clock = FakeClock()
    limiter = TokenBucketLimiter(per_minute=3, clock=clock)

    assert [limiter.acquire("alice") for _ in range(3)] == [0.0, 0.0, 0.0]
    retry_after = limiter.acquire("alice")
    assert retry_after == pytest.approx(20.0)  # one token every 60 / 3 seconds


def test_refills_over_time() -> None:
    clock = FakeClock()
    limiter = TokenBucketLimiter(per_minute=60, burst=1, clock=clock)

    assert limiter.acquire("k") == 0.0
    assert limiter.acquire("k") > 0
    clock.now += 1.0
    assert limiter.acquire("k") == 0.0


def test_keys_are_independent() -> None:
    limiter = TokenBucketLimiter(per_minute=1, clock=FakeClock())

    assert limiter.acquire("alice") == 0.0
    assert limiter.acquire("alice") > 0
    assert limiter.acquire("bob") == 0.0


def test_evicts_idle_buckets_when_full() -> None:
    clock = FakeClock()
    limiter = TokenBucketLimiter(per_minute=60, clock=clock, max_keys=2)
    limiter.acquire("a")
    limiter.acquire("b")
    clock.now += 120
    limiter.acquire("c")

    assert set(limiter._buckets) == {"c"}


def test_rejects_non_positive_rate() -> None:
    with pytest.raises(ValueError):
        TokenBucketLimiter(per_minute=0)


def test_registry_returns_one_limiter_per_scope_and_rate() -> None:
    reset_limiters()
    assert get_limiter("chat", 5) is get_limiter("chat", 5)
    assert get_limiter("chat", 5) is not get_limiter("chat", 6)
    assert get_limiter("chat", 5) is not get_limiter("upload", 5)
    reset_limiters()
