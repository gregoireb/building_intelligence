"""Small in-process token-bucket rate limiter.

State lives in the worker process: with N uvicorn workers the effective limit is N times the
configured one, and it resets on restart. Good enough to stop a runaway client or a script
hammering the LLM; a shared store (Redis) is needed for strict multi-instance quotas.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

DEFAULT_MAX_KEYS = 10_000


@dataclass
class _Bucket:
    tokens: float
    updated_at: float


class TokenBucketLimiter:
    """Allow `per_minute` requests per key on average, with bursts up to `burst`."""

    def __init__(
        self,
        per_minute: int,
        *,
        burst: int | None = None,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = DEFAULT_MAX_KEYS,
    ) -> None:
        if per_minute <= 0:
            raise ValueError("per_minute must be positive.")
        self.capacity = float(burst if burst is not None else per_minute)
        self.refill_per_second = per_minute / 60.0
        self._clock = clock
        self._max_keys = max_keys
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    def _refill(self, bucket: _Bucket, now: float) -> None:
        elapsed = max(0.0, now - bucket.updated_at)
        bucket.tokens = min(self.capacity, bucket.tokens + elapsed * self.refill_per_second)
        bucket.updated_at = now

    def _evict_full_buckets(self, now: float) -> None:
        for key in list(self._buckets):
            bucket = self._buckets[key]
            self._refill(bucket, now)
            if bucket.tokens >= self.capacity:
                del self._buckets[key]

    def acquire(self, key: str) -> float:
        """Consume one token. Return 0 when allowed, else the seconds to wait before retrying."""
        with self._lock:
            now = self._clock()
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self._max_keys:
                    self._evict_full_buckets(now)
                bucket = _Bucket(tokens=self.capacity, updated_at=now)
                self._buckets[key] = bucket
            else:
                self._refill(bucket, now)
            if bucket.tokens >= 1.0:
                bucket.tokens -= 1.0
                return 0.0
            return (1.0 - bucket.tokens) / self.refill_per_second


_limiters: dict[tuple[str, int], TokenBucketLimiter] = {}
_registry_lock = threading.Lock()


def get_limiter(scope: str, per_minute: int) -> TokenBucketLimiter:
    """Return the process-wide limiter for one scope (a new one if the limit setting changed)."""
    with _registry_lock:
        limiter = _limiters.get((scope, per_minute))
        if limiter is None:
            limiter = TokenBucketLimiter(per_minute)
            _limiters[(scope, per_minute)] = limiter
        return limiter


def reset_limiters() -> None:
    """Forget every bucket (tests)."""
    with _registry_lock:
        _limiters.clear()
