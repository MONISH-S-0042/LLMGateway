# tests/unit/test_idempotency.py

import json
import re

import pytest

from app import idempotency
from app.errors import InvalidRequestError
from app.schemas import ChatCompletionRequest
from tests.unit.fakes import FakeRedis

RKEY = "idem:1:abc"


def make_request(**overrides) -> ChatCompletionRequest:
    data = {"model": "groq/fast", "messages": [{"role": "user", "content": "Say hello."}]}
    data.update(overrides)
    return ChatCompletionRequest.model_validate(data)


# ---------- the header ----------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("abc", "abc"),
        ("  abc  ", "abc"),
        ("order-123/retry 2", "order-123/retry 2"),
        ("x" * 255, "x" * 255),
    ],
)
def test_valid_header_values(raw, expected):
    assert idempotency.read_header(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", "x" * 256, "bad\nvalue", "tab\there"])
def test_invalid_header_values_are_refused(raw):
    with pytest.raises(InvalidRequestError) as caught:
        idempotency.read_header(raw)
    assert caught.value.param == "Idempotency-Key"


# ---------- keys and fingerprints ----------


def test_the_clients_string_is_hashed_and_scoped_to_the_key():
    key = idempotency.redis_key(7, "order-1234")
    assert re.fullmatch(r"idem:7:[0-9a-f]{64}", key)
    assert "order-1234" not in key
    assert key == idempotency.redis_key(7, "order-1234")
    assert key != idempotency.redis_key(8, "order-1234")
    assert key != idempotency.redis_key(7, "order-1235")


def test_the_fingerprint_follows_the_request():
    base = idempotency.fingerprint(make_request())
    assert base == idempotency.fingerprint(make_request())
    other_text = make_request(messages=[{"role": "user", "content": "Say hi."}])
    assert base != idempotency.fingerprint(other_text)
    assert base != idempotency.fingerprint(make_request(temperature=0.5))
    assert base != idempotency.fingerprint(make_request(stream=True))


def test_the_fingerprint_ignores_field_order():
    a = {"model": "m", "messages": [{"role": "user", "content": "x"}], "foo": 1, "bar": 2}
    b = dict(reversed(list(a.items())))
    first = ChatCompletionRequest.model_validate(a)
    second = ChatCompletionRequest.model_validate(b)
    assert idempotency.fingerprint(first) == idempotency.fingerprint(second)


# ---------- claiming ----------


async def test_the_first_claim_wins():
    redis = FakeRedis()
    assert await idempotency.claim(redis, RKEY, "fp1") == ("claimed", None)
    assert json.loads(redis.data[RKEY]) == {"state": "in_progress", "fingerprint": "fp1"}
    assert redis.ttls[RKEY] == idempotency.IN_PROGRESS_SECONDS


async def test_a_second_claim_while_running_is_in_progress():
    redis = FakeRedis()
    await idempotency.claim(redis, RKEY, "fp1")
    state, record = await idempotency.claim(redis, RKEY, "fp1")
    assert state == "in_progress"
    assert record["state"] == "in_progress"


async def test_a_different_request_under_the_same_key_is_a_mismatch():
    redis = FakeRedis()
    await idempotency.claim(redis, RKEY, "fp1")
    assert (await idempotency.claim(redis, RKEY, "fp2"))[0] == "mismatch"
    await idempotency.complete(redis, RKEY, "fp1", {"a": 1}, {}, 5, 86400, 10_000)
    assert (await idempotency.claim(redis, RKEY, "fp2"))[0] == "mismatch"


async def test_a_finished_request_is_replayed():
    redis = FakeRedis()
    await idempotency.claim(redis, RKEY, "fp1")
    await idempotency.complete(redis, RKEY, "fp1", {"answer": 1}, {"X-A": "b"}, 42, 86400, 10_000)
    state, record = await idempotency.claim(redis, RKEY, "fp1")
    assert state == "replay"
    assert record["body"] == {"answer": 1}
    assert record["headers"] == {"X-A": "b"}
    assert record["cost_micro_usd"] == 42
    assert redis.ttls[RKEY] == 86400


async def test_a_result_that_is_too_big_is_not_kept_and_frees_the_claim():
    redis = FakeRedis()
    await idempotency.claim(redis, RKEY, "fp1")
    await idempotency.complete(redis, RKEY, "fp1", {"answer": "x" * 100}, {}, 1, 86400, 10)
    assert RKEY not in redis.data
    assert (await idempotency.claim(redis, RKEY, "fp1"))[0] == "claimed"


async def test_abandoning_lets_a_retry_run_for_real():
    redis = FakeRedis()
    await idempotency.claim(redis, RKEY, "fp1")
    await idempotency.abandon(redis, RKEY)
    assert (await idempotency.claim(redis, RKEY, "fp1"))[0] == "claimed"


@pytest.mark.parametrize("raw", ["garbage", "[]", '{"state": "done"}'])
async def test_a_damaged_record_means_we_cannot_tell(raw):
    redis = FakeRedis()
    redis.data[RKEY] = raw
    assert await idempotency.claim(redis, RKEY, "fp1") == ("unavailable", None)


async def test_a_redis_outage_never_raises():
    redis = FakeRedis(fail=True)
    assert await idempotency.claim(redis, RKEY, "fp1") == ("unavailable", None)
    await idempotency.complete(redis, RKEY, "fp1", {}, {}, 1, 60, 1000)
    await idempotency.abandon(redis, RKEY)


class ExpiresBetweenTheCalls(FakeRedis):
    # the claim fails because the key exists, but the key is gone when we look at it
    async def set(self, key, value, nx=False, ex=None):
        if not getattr(self, "_refused_once", False):
            self._refused_once = True
            return None
        return await super().set(key, value, nx=nx, ex=ex)


async def test_a_record_that_expires_in_between_is_claimed_on_the_second_try():
    assert await idempotency.claim(ExpiresBetweenTheCalls(), RKEY, "fp1") == ("claimed", None)


class NeverClaims(FakeRedis):
    async def set(self, key, value, nx=False, ex=None):
        return None


async def test_giving_up_after_two_tries_means_we_cannot_tell():
    assert await idempotency.claim(NeverClaims(), RKEY, "fp1") == ("unavailable", None)
