"""Periodic housekeeping jobs run inside the API (auth purge, audit retention purge).

Each job is a blocking callable run in a worker thread every `interval_seconds`; the first run
waits a random delay that spreads API replicas. Jobs serialize themselves across replicas (and
CLI runs) with a PostgreSQL advisory lock, so the loop needs no coordination.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)


async def run_periodically(job: Callable[[], Any], interval_seconds: int, name: str) -> None:
    """Run `job` every `interval_seconds` until cancelled; a failing run is logged and retried."""
    await asyncio.sleep(random.uniform(1, min(interval_seconds, 300)))  # noqa: S311 - not security
    while True:
        try:
            await asyncio.to_thread(job)
        except Exception:  # noqa: BLE001 - keep the loop alive; the next run retries
            logger.exception("%s failed.", name)
        await asyncio.sleep(interval_seconds)
