from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TypeVar


T = TypeVar("T")


async def async_retry(
    operation: Callable[[], Awaitable[T]],
    *,
    attempts: int,
    initial_delay_seconds: float,
    backoff_multiplier: float,
    label: str,
    logger: logging.Logger | None = None,
) -> T:
    total_attempts = max(1, attempts)
    delay_seconds = max(0.0, initial_delay_seconds)

    for attempt in range(1, total_attempts + 1):
        try:
            return await operation()
        except Exception as exc:
            if attempt >= total_attempts:
                if logger is not None:
                    logger.warning("%s failed after %s attempts: %s", label, attempt, exc)
                raise
            if logger is not None:
                logger.info("%s failed on attempt %s/%s: %s", label, attempt, total_attempts, exc)
            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            if backoff_multiplier > 0:
                delay_seconds *= backoff_multiplier

    raise RuntimeError(f"Retry loop exhausted unexpectedly for {label}.")
