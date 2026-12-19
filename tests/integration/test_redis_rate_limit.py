"""Rate limiting against a real Redis server (Lua script, TTL, atomicity across clients).

Uses TEST_REDIS_URL (environment or .env), default redis://:building@localhost:6379/15 (the
compose `redis` service); skipped when nothing answers there. Start it with
`docker compose --profile redis up -d redis`. Every test uses a unique key prefix and deletes its
keys afterwards.
"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest
import redis
from dotenv import dotenv_values

from backend.core.paths import REPO_ROOT
from backend.core.rate_limit import RedisBucketStore, TokenBucketLimiter

DEFAULT_TEST_REDIS_URL = "redis://:building@localhost:6379/15"


def _test_redis_url() -> str:
    return (
        os.getenv("TEST_REDIS_URL")
        or dotenv_values(REPO_ROOT / ".env").get("TEST_REDIS_URL")
        or DEFAULT_TEST_REDIS_URL
    )


@pytest.fixture(scope="module")
def redis_url() -> str:
    url = _test_redis_url()
    client = redis.Redis.from_url(url, socket_connect_timeout=0.5, socket_timeout=0.5)
    try:
        client.ping()
    except (redis.RedisError, OSError):
        pytest.skip("No Redis reachable at TEST_REDIS_URL.")
    finally:
        client.close()
    return url


@pytest.fixture
def prefix(redis_url: str) -> Iterator[str]:
    value = f"bi-test:{uuid.uuid4().hex}:"
    yield value
    client = redis.Redis.from_url(redis_url)
    keys = list(client.scan_iter(f"{value}*"))
    if keys:
        client.delete(*keys)
    client.close()


def _limiter(url: str, prefix: str, per_minute: int) -> TokenBucketLimiter:
    store = RedisBucketStore(redis.Redis.from_url(url), prefix=prefix)
    return TokenBucketLimiter(per_minute, store=store, scope="it")


def test_real_redis_limits_and_sets_ttl(redis_url: str, prefix: str) -> None:
    limiter = _limiter(redis_url, prefix, per_minute=2)
    assert [limiter.acquire("k") for _ in range(2)] == [0.0, 0.0]
    assert 0 < limiter.acquire("k") <= 30

    client = redis.Redis.from_url(redis_url)
    keys = list(client.scan_iter(f"{prefix}*"))
    assert len(keys) == 1
    assert 0 < client.pttl(keys[0]) <= 61_000
    client.close()


def test_real_redis_is_atomic_across_clients(redis_url: str, prefix: str) -> None:
    capacity, workers, attempts = 30, 10, 15
    limiters = [
        _limiter(redis_url, prefix, per_minute=capacity) for _ in range(workers)
    ]
    barrier = threading.Barrier(workers)

    def hammer(limiter: TokenBucketLimiter) -> int:
        barrier.wait()
        return sum(1 for _ in range(attempts) if limiter.acquire("shared") == 0.0)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        allowed = sum(pool.map(hammer, limiters))

    # Refill during the race is at most a token or so (30/min over well under a second).
    assert capacity <= allowed <= capacity + 1
