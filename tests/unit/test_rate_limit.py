"""Unit tests for the token-bucket rate limiter (memory store, Redis store, failure modes)."""

from __future__ import annotations

import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor

import fakeredis
import pytest
import redis

from backend.core import rate_limit
from backend.core.config import Settings
from backend.core.paths import REPO_ROOT
from backend.core.rate_limit import (
    AUTH_SCOPES,
    RateLimitStoreError,
    RedisBucketStore,
    TokenBucketLimiter,
    check_store_at_startup,
    failure_mode_for,
    get_limiter,
    reset_limiters,
)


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

    assert set(limiter.store._buckets) == {"default:c"}


def test_rejects_non_positive_rate() -> None:
    with pytest.raises(ValueError):
        TokenBucketLimiter(per_minute=0)


def test_registry_returns_one_limiter_per_scope_and_rate() -> None:
    reset_limiters()
    assert get_limiter("chat", 5) is get_limiter("chat", 5)
    assert get_limiter("chat", 5) is not get_limiter("chat", 6)
    assert get_limiter("chat", 5) is not get_limiter("upload", 5)
    reset_limiters()


# --- Redis store (fakeredis with Lua support) ---------------------------------------------


class BrokenScript:
    """Stands in for the registered Lua script of a Redis that refuses connections."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, **_kwargs):
        self.calls += 1
        raise redis.ConnectionError("Error connecting to redis://:secret@redis:6379")


class BrokenStore:
    """A store whose every call fails like an unreachable Redis."""

    def __init__(self) -> None:
        self.calls = 0

    def take(self, key: str, capacity: float, refill_per_second: float) -> float:
        self.calls += 1
        raise RateLimitStoreError("Redis error: ConnectionError", fresh=self.calls == 1)


@pytest.fixture
def fake_server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


def _redis_store(
    server: fakeredis.FakeServer, clock=None, **kwargs
) -> RedisBucketStore:
    client = fakeredis.FakeRedis(server=server)
    return RedisBucketStore(client, clock=clock, **kwargs)


def test_redis_store_allows_burst_then_blocks_and_refills(fake_server) -> None:
    clock = FakeClock()
    limiter = TokenBucketLimiter(
        per_minute=3, store=_redis_store(fake_server, clock), scope="chat"
    )

    assert [limiter.acquire("alice") for _ in range(3)] == [0.0, 0.0, 0.0]
    retry_after = limiter.acquire("alice")
    assert retry_after == pytest.approx(20.0)
    assert limiter.acquire("bob") == 0.0

    clock.now += 20
    assert limiter.acquire("alice") == 0.0
    assert limiter.acquire("alice") > 0


def test_redis_store_matches_memory_store(fake_server) -> None:
    clock = FakeClock()
    memory = TokenBucketLimiter(per_minute=6, burst=2, clock=clock)
    shared = TokenBucketLimiter(
        per_minute=6, burst=2, store=_redis_store(fake_server, clock)
    )
    for step in range(12):
        clock.now += 3.5 if step % 3 == 0 else 0.5
        assert shared.acquire("k") == pytest.approx(memory.acquire("k"))


def test_redis_keys_have_prefix_ttl_and_no_raw_identifier(fake_server) -> None:
    store = _redis_store(fake_server, prefix="test:rl:")
    limiter = TokenBucketLimiter(per_minute=60, store=store, scope="login")
    limiter.acquire("10.0.0.1|alice@example.com")

    client = fakeredis.FakeRedis(server=fake_server)
    keys = [key.decode() for key in client.keys("*")]
    assert keys == [store.redis_key("login:10.0.0.1|alice@example.com")]
    assert keys[0].startswith("test:rl:")
    assert "alice" not in keys[0] and "10.0.0.1" not in keys[0]
    # A full refill of 60 tokens at 1/s takes 60 s: the key expires a second after that.
    assert 60_000 < client.pttl(keys[0]) <= 61_000


def test_redis_store_uses_server_clock_without_injected_clock(fake_server) -> None:
    limiter = TokenBucketLimiter(per_minute=1, store=_redis_store(fake_server))
    assert limiter.acquire("k") == 0.0
    assert 0 < limiter.acquire("k") <= 60


def test_replicas_share_one_quota(fake_server) -> None:
    clock = FakeClock()
    replica_a = TokenBucketLimiter(
        per_minute=4, store=_redis_store(fake_server, clock), scope="chat"
    )
    replica_b = TokenBucketLimiter(
        per_minute=4, store=_redis_store(fake_server, clock), scope="chat"
    )

    results = [
        replica.acquire("u") for _ in range(3) for replica in (replica_a, replica_b)
    ]
    assert results == [0.0, 0.0, 0.0, 0.0, pytest.approx(15.0), pytest.approx(15.0)]


@pytest.mark.parametrize("kind", ["memory", "redis"])
def test_concurrent_acquires_never_exceed_capacity(kind: str, fake_server) -> None:
    """Many threads (and, for Redis, several clients) racing on one key: exactly `capacity` pass."""
    capacity, workers, attempts = 25, 8, 20
    clock = FakeClock()  # frozen: no refill during the race
    if kind == "memory":
        limiter = TokenBucketLimiter(per_minute=capacity, clock=clock)
        limiters = [limiter] * workers
    else:
        limiters = [
            TokenBucketLimiter(
                per_minute=capacity, store=_redis_store(fake_server, clock)
            )
            for _ in range(workers)
        ]
    barrier = threading.Barrier(workers)

    def hammer(limiter: TokenBucketLimiter) -> int:
        barrier.wait()
        return sum(1 for _ in range(attempts) if limiter.acquire("shared") == 0.0)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        allowed = sum(pool.map(hammer, limiters))

    assert allowed == capacity


# --- Failure handling -----------------------------------------------------------------------


def test_fail_open_allows_requests_and_warns_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    limiter = TokenBucketLimiter(
        per_minute=1, store=BrokenStore(), scope="chat", failure_mode="open"
    )
    with caplog.at_level(logging.WARNING, logger="backend.core.rate_limit"):
        assert [limiter.acquire("k") for _ in range(5)] == [0.0] * 5
    assert caplog.text.count("failing open for scope chat") == 1


def test_fail_closed_returns_retry_after() -> None:
    limiter = TokenBucketLimiter(
        per_minute=100,
        store=BrokenStore(),
        scope="login",
        failure_mode="closed",
        closed_retry_after=7,
    )
    assert limiter.acquire("k") == 7


def test_unreachable_redis_backs_off_and_never_leaks_the_url(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = [0.0]
    store = _redis_store(
        fakeredis.FakeServer(), retry_seconds=5, monotonic=lambda: now[0]
    )
    script = BrokenScript()
    store._script = script

    limiter = TokenBucketLimiter(
        per_minute=60, store=store, failure_mode="closed", closed_retry_after=5
    )
    with caplog.at_level(logging.DEBUG, logger="backend.core.rate_limit"):
        assert limiter.acquire("k") == 5
        assert limiter.acquire("k") == 5
        assert script.calls == 1  # second call skipped Redis during the back-off window
        now[0] = 6.0
        assert limiter.acquire("k") == 5
        assert script.calls == 2
    assert "secret" not in caplog.text


def test_redis_server_down_is_handled() -> None:
    server = fakeredis.FakeServer()
    server.connected = False
    limiter = TokenBucketLimiter(
        per_minute=1, store=_redis_store(server), failure_mode="open"
    )
    assert limiter.acquire("k") == 0.0
    assert limiter.acquire("k") == 0.0


@pytest.mark.parametrize(
    ("mode", "environment", "scope", "expected"),
    [
        ("auto", "dev", "login", "open"),
        ("auto", "prod", "login", "closed"),
        ("auto", "prod", "auth_ip", "closed"),
        ("auto", "prod", "chat", "open"),
        ("open", "prod", "login", "open"),
        ("closed", "dev", "chat", "closed"),
    ],
)
def test_failure_mode_resolution(
    mode: str, environment: str, scope: str, expected: str
) -> None:
    config = Settings(
        _env_file=None, ENVIRONMENT=environment, RATE_LIMIT_ON_STORE_ERROR=mode
    )
    assert failure_mode_for(scope, config) == expected


def test_auth_scopes_match_the_auth_routes() -> None:
    source = (REPO_ROOT / "backend" / "api" / "routes" / "auth.py").read_text()
    used = set(re.findall(r'enforce_limit\(\s*"([a-z_]+)"', source))
    assert used == AUTH_SCOPES


def test_redis_store_requires_url() -> None:
    with pytest.raises(ValueError, match="REDIS_URL"):
        Settings(_env_file=None, RATE_LIMIT_STORE="redis", REDIS_URL="")


def test_registry_builds_redis_limiters_from_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rate_limit.settings, "RATE_LIMIT_STORE", "redis")
    monkeypatch.setattr(rate_limit.settings, "REDIS_URL", "redis://localhost:1/0")
    monkeypatch.setattr(rate_limit.settings, "ENVIRONMENT", "prod")
    monkeypatch.setattr(rate_limit.settings, "RATE_LIMIT_ON_STORE_ERROR", "auto")
    reset_limiters()
    try:
        login = get_limiter("login", 5)
        chat = get_limiter("chat", 5)
        assert isinstance(login.store, RedisBucketStore)
        assert login.store is chat.store
        assert (login.failure_mode, chat.failure_mode) == ("closed", "open")
        # Nothing listens on port 1: no exception, a closed auth limiter and an open chat limiter.
        assert login.acquire("k") > 0
        assert chat.acquire("k") == 0.0
    finally:
        reset_limiters()


def test_startup_check_never_raises_when_redis_is_unreachable(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(rate_limit.settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(rate_limit.settings, "RATE_LIMIT_STORE", "redis")
    monkeypatch.setattr(rate_limit.settings, "REDIS_URL", "redis://localhost:1/0")
    reset_limiters()
    try:
        with caplog.at_level(logging.WARNING, logger="backend.core.rate_limit"):
            assert check_store_at_startup() is False
        assert "unreachable" in caplog.text
    finally:
        reset_limiters()
