import asyncio
import logging
import random
from collections.abc import AsyncIterator, Awaitable, Callable

from app.breaker import CircuitBreaker
from app.config import ModelEntry
from app.errors import (
    AllModelsUnavailableError,
    GatewayError,
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)

logger = logging.getLogger("gateway")


def backoff_delay(retry_index: int, base: float, cap: float) -> float:
    return random.uniform(0, min(cap, base * 2**retry_index))


async def call_with_retries[T](
    func: Callable[
        [], Awaitable[T]
    ],  # This is a function that is callable[can do func()], takes 0 args'[]' and returns a coroutine obj that can be awaited to get actual result of type 'T'
    *,
    max_attempts: int,
    base_delay: float,
    max_delay: float,
    label: str,
) -> T:
    failures = 0
    while True:
        try:
            return await func()
        except GatewayError as exc:
            failures += 1
            if not exc.retryable or failures >= max_attempts:
                raise
            delay = backoff_delay(failures - 1, base_delay, max_delay)
            logger.warning(
                "%s failed (%s); retry %d of %d in %.2fs",
                label,
                exc.message,
                failures,
                max_attempts - 1,
                delay,
            )
            await asyncio.sleep(delay)


async def open_stream_with_retries(
    open_stream: Callable[[], AsyncIterator[dict]],
    *,
    max_attempts: int,
    base_delay: float,
    max_delay: float,
    label: str,
) -> tuple[AsyncIterator[dict], dict]:
    async def attempt() -> tuple[AsyncIterator[dict], dict]:
        stream = open_stream()
        try:
            return stream, await anext(stream)
        except StopAsyncIteration:
            raise ProviderError("Provider returned an empty stream") from None

    return await call_with_retries(
        attempt,
        max_attempts=max_attempts,
        base_delay=base_delay,
        max_delay=max_delay,
        label=label,
    )


FALLBACK_ERRORS = (ProviderError, ProviderTimeoutError, ProviderRateLimitError)


async def with_fallbacks[T](
    candidates: list[ModelEntry],
    attempt: Callable[[ModelEntry], Awaitable[T]],
    breaker: CircuitBreaker | None = None,
) -> tuple[ModelEntry, T]:
    first_error: GatewayError | None = None
    for index, entry in enumerate(candidates):
        if breaker is not None and not await breaker.allow(entry.id):
            logger.info("%s skipped: circuit is open", entry.id)
            continue
        try:
            result = await attempt(entry)
        except FALLBACK_ERRORS as exc:
            if breaker is not None:
                await breaker.record_failure(entry.id)
            first_error = first_error or exc
            if index + 1 < len(candidates):
                logger.warning(
                    "%s failed (%s); falling back to %s",
                    entry.id,
                    exc.message,
                    candidates[index + 1].id,
                )
            continue
        if breaker is not None:
            await breaker.record_success(entry.id)
        return entry, result
    if first_error is not None:
        raise first_error
    raise AllModelsUnavailableError(
        "All models for this request are temporarily unavailable",
        headers={"Retry-After": "30"},
    )
