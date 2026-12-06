"""Bounded retries with backoff for connector I/O.

Use :func:`retry_async` around one provider request. It retries only what :func:`classify` says is retryable, honours
``retry_after`` (and refuses to sleep longer than ``max_retry_after_seconds``: the failure is raised instead), and is
bounded by ``max_retries``. A *rate-limited* request was not processed and may be repeated whatever it does;
everything else is repeated only for ``idempotent`` operations (reads: the default). Connectors are read-only, so
this is the usual case; pass ``idempotent=False`` for a query sent as POST that has side effects.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

from webmind.connector_sdk.errors import classify

T = TypeVar("T")


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int = 3
    backoff_seconds: float = 0.5
    max_backoff_seconds: float = 30.0
    max_retry_after_seconds: float = 60.0

    def delay(self, attempt: int) -> float:
        base = min(self.max_backoff_seconds, self.backoff_seconds * (2**attempt))
        return base * (0.5 + random.random() / 2)  # noqa: S311 - jitter, not security


async def retry_async(
    operation: Callable[[], Awaitable[T]],
    policy: RetryPolicy = RetryPolicy(),  # noqa: B008 - frozen
    *,
    idempotent: bool = True,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    on_retry: Callable[[int, BaseException, float], None] | None = None,
) -> T:
    attempt = 0
    while True:
        try:
            return await operation()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            info = classify(exc)
            retry = info.retryable and attempt < policy.max_retries and (idempotent or info.category == "rate_limited")
            if not retry:
                raise
            wait = policy.delay(attempt)
            if info.retry_after is not None:
                if info.retry_after > policy.max_retry_after_seconds:
                    raise  # the provider wants a longer pause than we are willing to take: fail, do not hammer
                wait = info.retry_after  # the provider's instruction wins over our own backoff
            if on_retry is not None:
                on_retry(attempt + 1, exc, wait)
            await sleep(wait)
            attempt += 1
