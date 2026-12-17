"""Exponential backoff retry engine with jitter and observability callbacks."""

import asyncio
import logging
import random
from dataclasses import dataclass
from typing import Awaitable, Callable, TypeVar

from app.core.exceptions import TransientExternalError

logger = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass(frozen=True)
class RetryPolicy:
    """Immutable retry policy governing exponential backoff behavior."""

    max_attempts: int = 3
    base_delay_seconds: float = 0.5
    max_delay_seconds: float = 8.0
    backoff_factor: float = 2.0
    jitter_ratio: float = 0.2

    def compute_delay(self, attempt_number: int) -> float:
        """Calculate bounded exponential backoff delay with optional jitter.

        attempt_number is 1-indexed (1 = delay after the first failure).
        """
        if self.base_delay_seconds <= 0:
            return 0.0
        raw_delay = self.base_delay_seconds * (self.backoff_factor ** (attempt_number - 1))
        capped_delay = min(raw_delay, self.max_delay_seconds)
        if self.jitter_ratio > 0:
            jitter_span = capped_delay * self.jitter_ratio
            capped_delay = max(0.0, capped_delay + random.uniform(-jitter_span, jitter_span))
        return round(capped_delay, 4)


@dataclass
class RetryOutcome:
    """Result metadata returned alongside the successful callable output."""

    attempts_used: int
    total_backoff_seconds: float


async def execute_with_retry(
    operation: Callable[[], Awaitable[T]],
    *,
    policy: RetryPolicy,
    retryable_exceptions: tuple[type[Exception], ...] = (TransientExternalError,),
    operation_name: str = "external_call",
    on_retry: Callable[[int, int, float, Exception], None] | None = None,
) -> tuple[T, RetryOutcome]:
    """Execute an async operation with exponential backoff retries on transient failures.

    Permanent errors (not in retryable_exceptions) fail immediately without wasting retries.
    Raises the final exception when all retry attempts are exhausted.
    """
    total_backoff = 0.0
    last_exception: Exception | None = None

    for attempt in range(1, policy.max_attempts + 1):
        try:
            result = await operation()
            return result, RetryOutcome(
                attempts_used=attempt,
                total_backoff_seconds=round(total_backoff, 4),
            )
        except retryable_exceptions as exc:
            last_exception = exc
            if attempt >= policy.max_attempts:
                logger.error(
                    "Operation '%s' exhausted all %d attempts: %s",
                    operation_name,
                    policy.max_attempts,
                    exc,
                    extra={"attempt": attempt},
                )
                raise

            delay = policy.compute_delay(attempt)
            total_backoff += delay
            logger.warning(
                "Transient failure in '%s' (attempt %d/%d). Retrying in %.2fs: %s",
                operation_name,
                attempt,
                policy.max_attempts,
                delay,
                exc,
                extra={"attempt": attempt},
            )
            if on_retry is not None:
                on_retry(attempt, policy.max_attempts, delay, exc)

            if delay > 0:
                await asyncio.sleep(delay)

    # Defensive safeguard — loop always returns or raises
    assert last_exception is not None
    raise last_exception
