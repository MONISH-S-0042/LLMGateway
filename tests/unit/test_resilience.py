# tests/unit/test_resilience.py

import pytest

from app.config import ModelEntry
from app.errors import (
    AllModelsUnavailableError,
    InvalidRequestError,
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)
from app.resilience import (
    backoff_delay,
    call_with_retries,
    open_stream_with_retries,
    with_fallbacks,
)

# tiny delays, so retries are instant in tests
FAST = {"max_attempts": 3, "base_delay": 0.001, "max_delay": 0.005, "label": "test"}


def scripted(outcomes):
    # returns an async function that gives (or raises) the next outcome on every call
    calls = []

    async def func():
        calls.append(1)
        outcome = outcomes[len(calls) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return func, calls


def transient():
    return ProviderError("503", retryable=True)


# ---------- backoff ----------


def test_backoff_stays_within_the_growing_limit():
    for retry_index, limit in [(0, 0.5), (1, 1.0), (2, 2.0)]:
        delays = [backoff_delay(retry_index, base=0.5, cap=4.0) for _ in range(200)]
        assert all(0 <= delay <= limit for delay in delays)  # never above the limit
        assert max(delays) > limit / 2  # and it really is random across the range


def test_backoff_is_capped():
    assert all(backoff_delay(10, base=0.5, cap=4.0) <= 4.0 for _ in range(200))


# ---------- retries ----------


async def test_success_on_the_first_try():
    func, calls = scripted(["ok"])
    assert await call_with_retries(func, **FAST) == "ok"
    assert len(calls) == 1


async def test_transient_errors_are_retried_until_success():
    func, calls = scripted([transient(), transient(), "ok"])
    assert await call_with_retries(func, **FAST) == "ok"
    assert len(calls) == 3


async def test_gives_up_after_max_attempts_with_the_last_error():
    errors = [ProviderError(f"fail {i}", retryable=True) for i in range(3)]
    func, calls = scripted(errors)
    with pytest.raises(ProviderError) as info:
        await call_with_retries(func, **FAST)
    assert len(calls) == 3
    assert info.value is errors[2]  # the error from the final attempt


@pytest.mark.parametrize(
    "error",
    [
        InvalidRequestError("bad request"),
        ProviderTimeoutError("too slow"),
        ProviderRateLimitError("quota"),
        ProviderError("Groq error 401"),  # a provider error that is not marked retryable
    ],
    ids=["400", "timeout", "429", "401"],
)
async def test_non_retryable_errors_are_raised_at_once(error):
    func, calls = scripted([error, "never reached"])
    with pytest.raises(type(error)):
        await call_with_retries(func, **FAST)
    assert len(calls) == 1


async def test_unexpected_exceptions_are_not_retried():
    func, calls = scripted([RuntimeError("a bug"), "ok"])
    with pytest.raises(RuntimeError):
        await call_with_retries(func, **FAST)
    assert len(calls) == 1


async def test_one_attempt_means_no_retries():
    func, calls = scripted([transient(), "ok"])
    with pytest.raises(ProviderError):
        await call_with_retries(func, max_attempts=1, base_delay=0.001, max_delay=0.005, label="t")
    assert len(calls) == 1


# ---------- retries for streams ----------


def stream_factory(plan):
    # plan[i] says how the i-th opening behaves: an error before the first chunk, or its chunks
    opens = []

    def open_stream():
        opens.append(1)
        behaviour = plan[len(opens) - 1]

        async def gen():
            if isinstance(behaviour, Exception):
                raise behaviour
            for chunk in behaviour:
                yield chunk

        return gen()

    return open_stream, opens


async def test_stream_open_is_retried_before_the_first_chunk():
    open_stream, opens = stream_factory([transient(), [{"n": 1}, {"n": 2}]])
    stream, first = await open_stream_with_retries(open_stream, **FAST)
    assert first == {"n": 1}  # the first chunk is handed back separately
    assert [chunk async for chunk in stream] == [{"n": 2}]  # the stream continues after it
    assert len(opens) == 2


async def test_stream_gives_up_after_max_attempts():
    open_stream, opens = stream_factory([transient(), transient(), transient()])
    with pytest.raises(ProviderError):
        await open_stream_with_retries(open_stream, **FAST)
    assert len(opens) == 3


async def test_stream_error_that_is_not_transient_is_not_retried():
    open_stream, opens = stream_factory([InvalidRequestError("bad"), [{"n": 1}]])
    with pytest.raises(InvalidRequestError):
        await open_stream_with_retries(open_stream, **FAST)
    assert len(opens) == 1


async def test_empty_stream_is_an_error_and_is_not_retried():
    open_stream, opens = stream_factory([[], [{"n": 1}]])
    with pytest.raises(ProviderError, match="empty stream"):
        await open_stream_with_retries(open_stream, **FAST)
    assert len(opens) == 1


# ---------- fallbacks ----------

A = ModelEntry(id="groq/a", provider="groq", upstream_model="a")
B = ModelEntry(id="gemini/b", provider="gemini", upstream_model="b")
C = ModelEntry(id="groq/c", provider="groq", upstream_model="c")


def make_attempt(plan):
    # an attempt function that raises plan[model_id] if there is one, otherwise answers
    calls = []

    async def attempt(entry):
        calls.append(entry.id)
        if entry.id in plan:
            raise plan[entry.id]
        return f"answer from {entry.id}"

    return attempt, calls


class FakeBreaker:
    # stands in for the Redis circuit breaker: same three methods, state kept in lists
    def __init__(self, open_models=()):
        self.open_models = set(open_models)
        self.failures = []
        self.successes = []

    async def allow(self, model_id):
        return model_id not in self.open_models

    async def record_failure(self, model_id):
        self.failures.append(model_id)

    async def record_success(self, model_id):
        self.successes.append(model_id)


async def test_primary_model_serves_when_healthy():
    attempt, calls = make_attempt({})
    served, result = await with_fallbacks([A, B, C], attempt)
    assert served is A
    assert result == "answer from groq/a"
    assert calls == ["groq/a"]


async def test_falls_back_when_the_primary_fails():
    attempt, calls = make_attempt({"groq/a": ProviderError("A 503")})
    served, _ = await with_fallbacks([A, B, C], attempt)
    assert served is B
    assert calls == ["groq/a", "gemini/b"]


async def test_timeouts_and_provider_rate_limits_also_fall_back():
    plan = {
        "groq/a": ProviderTimeoutError("A slow"),
        "gemini/b": ProviderRateLimitError("B quota"),
    }
    attempt, calls = make_attempt(plan)
    served, _ = await with_fallbacks([A, B, C], attempt)
    assert served is C
    assert calls == ["groq/a", "gemini/b", "groq/c"]


async def test_when_everything_fails_the_first_error_is_raised():
    plan = {
        "groq/a": ProviderError("A down"),
        "gemini/b": ProviderError("B down"),
        "groq/c": ProviderError("C down"),
    }
    attempt, calls = make_attempt(plan)
    with pytest.raises(ProviderError, match="A down"):
        await with_fallbacks([A, B, C], attempt)
    assert calls == ["groq/a", "gemini/b", "groq/c"]  # all were tried


async def test_a_bad_request_does_not_fall_back():
    attempt, calls = make_attempt({"groq/a": InvalidRequestError("bad param")})
    with pytest.raises(InvalidRequestError):
        await with_fallbacks([A, B, C], attempt)
    assert calls == ["groq/a"]  # no other model was tried


async def test_open_circuit_skips_the_model_without_calling_it():
    breaker = FakeBreaker(open_models={"groq/a"})
    attempt, calls = make_attempt({})
    served, _ = await with_fallbacks([A, B, C], attempt, breaker)
    assert served is B
    assert calls == ["gemini/b"]  # A was never called
    assert breaker.failures == []  # skipping is not a failure
    assert breaker.successes == ["gemini/b"]


async def test_breaker_is_told_about_failures_and_successes():
    breaker = FakeBreaker()
    attempt, _ = make_attempt({"groq/a": ProviderError("A down")})
    await with_fallbacks([A, B], attempt, breaker)
    assert breaker.failures == ["groq/a"]
    assert breaker.successes == ["gemini/b"]


async def test_all_circuits_open_gives_a_503_without_any_call():
    breaker = FakeBreaker(open_models={"groq/a", "gemini/b"})
    attempt, calls = make_attempt({})
    with pytest.raises(AllModelsUnavailableError) as info:
        await with_fallbacks([A, B], attempt, breaker)
    assert calls == []
    assert info.value.status_code == 503
    assert info.value.headers == {"Retry-After": "30"}


async def test_skipped_models_are_not_errors_so_the_real_error_is_raised():
    breaker = FakeBreaker(open_models={"groq/a", "groq/c"})
    attempt, calls = make_attempt({"gemini/b": ProviderError("B down")})
    with pytest.raises(ProviderError, match="B down"):
        await with_fallbacks([A, B, C], attempt, breaker)
    assert calls == ["gemini/b"]
