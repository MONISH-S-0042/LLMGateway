# tests/api/test_idempotency.py

import asyncio
import json

from tests.api.helpers import redis_down
from tests.api.support import body, new_cache_key, plain, warm_up


async def post(gw, key: str, idem: str, request_body: dict | None = None):
    response = await gw.post_chat(
        key, plain() if request_body is None else request_body, {"Idempotency-Key": idem}
    )
    await gw.drain()
    return response


async def test_a_retry_with_the_same_key_gets_the_first_result_back(gw):
    key = (await gw.create_key())["key"]
    first = await post(gw, key, "order-1")
    second = await post(gw, key, "order-1")
    assert (first.status_code, second.status_code) == (200, 200)
    assert "idempotent-replayed" not in first.headers
    assert second.headers["idempotent-replayed"] == "true"
    assert second.json() == first.json()
    assert gw.fake_stats["requests"] == 1

    original, replay = await gw.usage_rows()
    assert (original.cache_status, original.cost_micro_usd) == (None, 42)
    assert (replay.cache_status, replay.status) == ("idempotent-replay", "success")
    assert (replay.cost_micro_usd, replay.saved_micro_usd) == (0, 42)
    assert replay.request_id != original.request_id


async def test_the_same_key_with_a_different_request_is_refused(gw):
    key = (await gw.create_key())["key"]
    await post(gw, key, "order-2")
    response = await post(gw, key, "order-2", plain("Say hello in Hindi."))
    assert response.status_code == 400
    assert response.json()["error"]["param"] == "Idempotency-Key"
    assert gw.fake_stats["requests"] == 1


async def test_keys_do_not_share_idempotency_records(gw):
    one = await gw.create_key(name="one")
    two = await gw.create_key(name="two")
    await post(gw, one["key"], "same-string")
    response = await post(gw, two["key"], "same-string")
    assert response.status_code == 200
    assert "idempotent-replayed" not in response.headers
    assert gw.fake_stats["requests"] == 2


async def test_a_new_string_runs_a_new_request(gw):
    key = (await gw.create_key())["key"]
    await post(gw, key, "first-try")
    response = await post(gw, key, "second-try")
    assert "idempotent-replayed" not in response.headers
    assert gw.fake_stats["requests"] == 2


async def test_a_retry_while_the_first_attempt_is_running_gets_a_409(gw):
    gw.set_fake(latency_ms=800)
    key = (await gw.create_key())["key"]
    await warm_up(gw)
    responses = await asyncio.gather(*[post(gw, key, "slow-1") for _ in range(3)])
    assert sorted(r.status_code for r in responses) == [200, 409, 409]
    conflicts = [r for r in responses if r.status_code == 409]
    assert all(r.json()["error"]["param"] == "Idempotency-Key" for r in conflicts)
    assert gw.fake_stats["requests"] == 1
    retry = await post(gw, key, "slow-1")
    assert retry.headers["idempotent-replayed"] == "true"


async def test_streamed_requests_cannot_use_idempotency_keys_yet(gw):
    key = (await gw.create_key())["key"]
    response = await post(gw, key, "stream-1", plain(stream=True))
    assert response.status_code == 400
    assert response.json()["error"]["param"] == "stream"
    assert gw.fake_stats["requests"] == 0
    assert await gw.redis_keys("idem:*") == []


async def test_the_header_length_is_limited(gw):
    key = (await gw.create_key())["key"]
    assert (await post(gw, key, "x" * 255)).status_code == 200
    too_long = await post(gw, key, "y" * 256)
    assert too_long.status_code == 400
    assert too_long.json()["error"]["param"] == "Idempotency-Key"


async def test_a_failed_attempt_can_be_retried_for_real(gw):
    key = (await gw.create_key())["key"]
    gw.set_fake(fail_models={"fast-up": 400})
    failed = await post(gw, key, "retry-me")
    assert failed.status_code == 400
    assert await gw.redis_keys("idem:*") == []  # the claim was released

    gw.set_fake(fail_models={})
    retry = await post(gw, key, "retry-me")
    assert retry.status_code == 200
    assert "idempotent-replayed" not in retry.headers
    assert [r.http_status for r in await gw.usage_rows()] == [400, 200]


async def test_the_stored_record_is_hashed_and_expires(gw):
    created = await gw.create_key()
    await post(gw, created["key"], "demo-record")
    [redis_key] = await gw.redis_keys("idem:*")
    assert redis_key.startswith(f"idem:{created['id']}:")
    assert "demo-record" not in redis_key
    record = json.loads(await gw.redis.get(redis_key))
    assert (record["state"], record["cost_micro_usd"]) == ("done", 42)
    assert record["body"]["choices"][0]["finish_reason"] == "stop"
    assert 86000 < await gw.redis.ttl(redis_key) <= 86400


async def test_a_replay_keeps_the_fallback_headers(gw):
    gw.set_fake(fail_models={"fast-up": 503})
    key = (await gw.create_key())["key"]
    first = await post(gw, key, "fb-1")
    second = await post(gw, key, "fb-1")
    for response in (first, second):
        assert response.headers["x-gateway-fallback-from"] == "groq/fast"
        assert response.headers["x-gateway-served-model"] == "groq/smart"
    assert second.headers["idempotent-replayed"] == "true"
    assert gw.fake_stats["requests"] == 4  # three failed attempts and one answer, run once


async def test_a_replay_still_counts_against_the_request_limit(gw):
    key = (await gw.create_key(rpm_limit=2))["key"]
    assert (await post(gw, key, "lim-1")).status_code == 200
    assert (await post(gw, key, "lim-1")).headers["idempotent-replayed"] == "true"
    assert (await post(gw, key, "lim-1")).status_code == 429


async def test_idempotency_and_the_cache_work_together(gw):
    key = (await new_cache_key(gw))["key"]
    first = await post(gw, key, "k1", body())
    second = await post(gw, key, "k2", body())
    third = await post(gw, key, "k2", body())
    assert first.headers["x-gateway-cache"] == "miss"
    assert second.headers["x-gateway-cache"] == "hit"
    assert third.headers["idempotent-replayed"] == "true"
    assert gw.fake_stats["requests"] == 1


async def test_the_header_is_ignored_when_redis_is_down(gw):
    key = (await gw.create_key())["key"]
    async with redis_down(gw):
        first = await post(gw, key, "down-1")
        second = await post(gw, key, "down-1")
    assert (first.status_code, second.status_code) == (200, 200)
    assert "idempotent-replayed" not in second.headers
    assert gw.fake_stats["requests"] == 2
