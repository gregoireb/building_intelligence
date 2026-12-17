"""Token-bucket rate limiter with a pluggable bucket store.

Two stores (`RATE_LIMIT_STORE`):

- `memory` (default): buckets live in the worker process. With N workers or replicas the
  effective limit is N times the configured one, and it resets on restart.
- `redis`: buckets live in Redis and are updated atomically by a Lua script, so every worker and
  replica shares one quota. Keys carry a TTL (the time to refill a full bucket) and a prefix
  (`RATE_LIMIT_REDIS_PREFIX`); the caller's key is hashed, so no email or IP lands in Redis.

When Redis cannot answer, the limiter never raises: per `RATE_LIMIT_ON_STORE_ERROR` it fails
open (the request is allowed, a warning is logged) or closed (the caller gets a retry delay of
`RATE_LIMIT_REDIS_RETRY_SECONDS`, i.e. a 429 with `Retry-After`). After an error Redis is skipped
for `RATE_LIMIT_REDIS_RETRY_SECONDS`, so a dead server does not add its timeout to every request.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

import redis

from backend.core.config import Settings, settings

logger = logging.getLogger(__name__)

DEFAULT_MAX_KEYS = 10_000

FailureMode = Literal["open", "closed"]

# Scopes of the unauthenticated / credential endpoints (backend/api/routes/auth.py). With
# RATE_LIMIT_ON_STORE_ERROR=auto they fail closed in staging/prod: whoever can take the shared
# store down must not get unlimited password guesses.
AUTH_SCOPES = frozenset(
    {"auth_ip", "login", "mfa_manage", "mfa_verify", "password_change", "password_reset_request"}
)


class RateLimitStoreError(RuntimeError):
    """The shared store could not answer (unreachable, timeout, script error).

    `fresh` is true for the error that opened the back-off window (worth a warning); requests
    short-circuited during that window raise with `fresh=False`.
    """

    def __init__(self, message: str, *, fresh: bool) -> None:
        super().__init__(message)
        self.fresh = fresh


class BucketStore(Protocol):
    def take(self, key: str, capacity: float, refill_per_second: float) -> float:
        """Consume one token from bucket `key`. Return 0 when allowed, else seconds to wait.

        Raise RateLimitStoreError when the store cannot answer.
        """
        ...


@dataclass
class _Bucket:
    tokens: float
    updated_at: float


class MemoryBucketStore:
    """Process-local buckets guarded by a lock, at most `max_keys` of them."""

    def __init__(
        self, *, clock: Callable[[], float] = time.monotonic, max_keys: int = DEFAULT_MAX_KEYS
    ) -> None:
        self._clock = clock
        self._max_keys = max_keys
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _refill(bucket: _Bucket, now: float, capacity: float, refill_per_second: float) -> None:
        elapsed = max(0.0, now - bucket.updated_at)
        bucket.tokens = min(capacity, bucket.tokens + elapsed * refill_per_second)
        bucket.updated_at = now

    def _evict_full_buckets(self, now: float, capacity: float, refill_per_second: float) -> None:
        for key in list(self._buckets):
            bucket = self._buckets[key]
            self._refill(bucket, now, capacity, refill_per_second)
            if bucket.tokens >= capacity:
                del self._buckets[key]

    def take(self, key: str, capacity: float, refill_per_second: float) -> float:
        with self._lock:
            now = self._clock()
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self._max_keys:
                    self._evict_full_buckets(now, capacity, refill_per_second)
                bucket = _Bucket(tokens=capacity, updated_at=now)
                self._buckets[key] = bucket
            else:
                self._refill(bucket, now, capacity, refill_per_second)
            if bucket.tokens >= 1.0:
                bucket.tokens -= 1.0
                return 0.0
            return (1.0 - bucket.tokens) / refill_per_second


# Atomic token bucket. KEYS[1]: bucket hash {tokens, ts}. ARGV: capacity, refill per second,
# TTL in ms and, optionally, the current time in seconds (tests). Without it the Redis server
# clock (TIME) is used, so replicas with skewed clocks agree. The result is a string because
# Redis truncates Lua numbers to integers.
TOKEN_BUCKET_LUA = """
local capacity = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local ttl_ms = tonumber(ARGV[3])
local now = tonumber(ARGV[4])
if now == nil then
  local t = redis.call('TIME')
  now = tonumber(t[1]) + tonumber(t[2]) / 1000000
end
local state = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts = tonumber(state[2])
if tokens == nil or ts == nil then
  tokens = capacity
  ts = now
end
tokens = math.min(capacity, tokens + math.max(0, now - ts) * rate)
local retry_after = 0
if tokens >= 1 then
  tokens = tokens - 1
else
  retry_after = (1 - tokens) / rate
end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(now))
redis.call('PEXPIRE', KEYS[1], ttl_ms)
return tostring(retry_after)
"""


class RedisBucketStore:
    """Buckets shared by every process through Redis (one atomic script call per request)."""

    def __init__(
        self,
        client: redis.Redis,
        *,
        prefix: str = "bi:ratelimit:",
        retry_seconds: float = 5.0,
        clock: Callable[[], float] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._prefix = prefix
        self._retry_seconds = retry_seconds
        # Tests only: send this time to the script instead of using the Redis server clock.
        self._clock = clock
        self._monotonic = monotonic
        self._script = client.register_script(TOKEN_BUCKET_LUA)
        self._unavailable_until = 0.0
        self._state_lock = threading.Lock()

    def redis_key(self, key: str) -> str:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
        return f"{self._prefix}{digest}"

    def take(self, key: str, capacity: float, refill_per_second: float) -> float:
        if self._monotonic() < self._unavailable_until:
            raise RateLimitStoreError("Redis skipped after a recent error.", fresh=False)
        ttl_ms = int((capacity / refill_per_second + 1.0) * 1000)
        args: list[float | int] = [capacity, refill_per_second, ttl_ms]
        if self._clock is not None:
            args.append(self._clock())
        try:
            result = self._script(keys=[self.redis_key(key)], args=args)
            return float(result.decode() if isinstance(result, bytes) else result)
        except (redis.RedisError, OSError, ValueError) as exc:
            with self._state_lock:
                fresh = self._monotonic() >= self._unavailable_until
                self._unavailable_until = self._monotonic() + self._retry_seconds
            # Only the exception type: messages may echo the connection URL.
            raise RateLimitStoreError(f"Redis error: {type(exc).__name__}", fresh=fresh) from exc

    def ping(self) -> bool:
        try:
            return bool(self._client.ping())
        except (redis.RedisError, OSError):
            return False

    def close(self) -> None:
        self._client.close()


class TokenBucketLimiter:
    """Allow `per_minute` requests per key on average, with bursts up to `burst`.

    `scope` namespaces the keys in the store. `failure_mode` decides what happens when the store
    cannot answer: `open` allows the request, `closed` returns `closed_retry_after`.
    """

    def __init__(
        self,
        per_minute: int,
        *,
        burst: int | None = None,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = DEFAULT_MAX_KEYS,
        store: BucketStore | None = None,
        scope: str = "default",
        failure_mode: FailureMode = "open",
        closed_retry_after: float = 5.0,
    ) -> None:
        if per_minute <= 0:
            raise ValueError("per_minute must be positive.")
        self.capacity = float(burst if burst is not None else per_minute)
        self.refill_per_second = per_minute / 60.0
        self.scope = scope
        self.failure_mode: FailureMode = failure_mode
        self._closed_retry_after = closed_retry_after
        self.store: BucketStore = store or MemoryBucketStore(clock=clock, max_keys=max_keys)

    def acquire(self, key: str) -> float:
        """Consume one token. Return 0 when allowed, else the seconds to wait before retrying."""
        try:
            return self.store.take(f"{self.scope}:{key}", self.capacity, self.refill_per_second)
        except RateLimitStoreError as exc:
            # One warning per back-off window, not one per request during an outage.
            log = logger.warning if exc.fresh else logger.debug
            if self.failure_mode == "closed":
                log(
                    "Rate-limit store unavailable (%s); failing closed for scope %s.",
                    exc,
                    self.scope,
                )
                return self._closed_retry_after
            log("Rate-limit store unavailable (%s); failing open for scope %s.", exc, self.scope)
            return 0.0


def failure_mode_for(scope: str, config: Settings) -> FailureMode:
    """Resolve RATE_LIMIT_ON_STORE_ERROR for one scope (`auto`: see AUTH_SCOPES)."""
    mode = config.RATE_LIMIT_ON_STORE_ERROR
    if mode != "auto":
        return mode
    if config.is_strict_environment and scope in AUTH_SCOPES:
        return "closed"
    return "open"


def build_redis_store(config: Settings) -> RedisBucketStore:
    """Redis store from the settings. The connection is lazy: nothing is contacted here."""
    client = redis.Redis.from_url(
        config.REDIS_URL,
        socket_timeout=config.RATE_LIMIT_REDIS_TIMEOUT_SECONDS,
        socket_connect_timeout=config.RATE_LIMIT_REDIS_TIMEOUT_SECONDS,
        health_check_interval=30,
    )
    return RedisBucketStore(
        client,
        prefix=config.RATE_LIMIT_REDIS_PREFIX,
        retry_seconds=config.RATE_LIMIT_REDIS_RETRY_SECONDS,
    )


_limiters: dict[tuple[str, int], TokenBucketLimiter] = {}
_redis_store: RedisBucketStore | None = None
_registry_lock = threading.Lock()


def _shared_redis_store() -> RedisBucketStore:
    """The process-wide Redis store (callers hold _registry_lock)."""
    global _redis_store
    if _redis_store is None:
        _redis_store = build_redis_store(settings)
    return _redis_store


def get_limiter(scope: str, per_minute: int) -> TokenBucketLimiter:
    """Return the process-wide limiter for one scope (a new one if the limit setting changed)."""
    with _registry_lock:
        limiter = _limiters.get((scope, per_minute))
        if limiter is None:
            store = _shared_redis_store() if settings.RATE_LIMIT_STORE == "redis" else None
            limiter = TokenBucketLimiter(
                per_minute,
                store=store,
                scope=scope,
                failure_mode=failure_mode_for(scope, settings),
                closed_retry_after=settings.RATE_LIMIT_REDIS_RETRY_SECONDS,
            )
            _limiters[(scope, per_minute)] = limiter
        return limiter


def check_store_at_startup() -> bool:
    """Log whether the configured shared store answers; True when it does or none is used.

    Never raises: while Redis is down, requests fail open or closed per RATE_LIMIT_ON_STORE_ERROR.
    """
    if not settings.RATE_LIMIT_ENABLED or settings.RATE_LIMIT_STORE != "redis":
        return True
    with _registry_lock:
        store = _shared_redis_store()
    if store.ping():
        logger.info("Rate-limit store: Redis reachable.")
        return True
    logger.warning(
        "Rate-limit store: Redis unreachable at startup; requests fail open or closed per "
        "RATE_LIMIT_ON_STORE_ERROR until it answers."
    )
    return False


def reset_limiters() -> None:
    """Forget every limiter and the Redis client (tests). Buckets in Redis are left to expire."""
    global _redis_store
    with _registry_lock:
        _limiters.clear()
        if _redis_store is not None:
            _redis_store.close()
            _redis_store = None
