# tests/api/test_cache.py

import asyncio
import json
import re

import pytest

from tests.api.helpers import ADMIN, DropsMidStream, redis_down, sse_events
from tests.api.support import (
    ScriptedProvider,
    body,
    new_cache_key,
    send,
    spent_micro,
    used_tokens,
)


def cache_status(response) -> str | None:
    return response.headers.get("x-gateway-cache")


# ---------- hits and misses ----------


async def test_a_repeated_deterministic_request_is_served_from_the_cache(gw):
    created = await new_cache_key(gw)
    first = await send(gw, created["key"])
    second = await send(gw, created["key"])
    assert (first.status_code, second.status_code) == (200, 200)
    assert cache_status(first) == "miss"
    assert "age" not in first.headers
    assert cache_status(second) == "hit"
    assert second.headers["age"].isdigit()
    assert second.json() == first.json()
    assert gw.fake_stats["requests"] == 1

    miss, hit = await gw.usage_rows()
    assert (miss.cache_status, miss.cost_micro_usd, miss.saved_micro_usd) == ("miss", 42, 0)
    assert (hit.cache_status, hit.status, hit.http_status) == ("hit", "success", 200)
    assert (hit.cost_micro_usd, hit.saved_micro_usd) == (0, 42)
    assert (hit.prompt_tokens, hit.total_tokens) == (None, None)
    assert (hit.model, hit.provider, hit.stream) == ("groq/fast", "groq", False)


async def test_the_cache_is_off_unless_the_key_opts_in(gw):
    key = (await gw.create_key())["key"]
    for headers in (None, None, {"X-Gateway-Cache": "bypass"}):
        response = await send(gw, key, headers=headers)
        assert cache_status(response) is None
    assert gw.fake_stats["requests"] == 3
    assert await gw.redis_keys("cache:*") == []
    assert [r.cache_status for r in await gw.usage_rows()] == [None, None, None]


@pytest.mark.parametrize("temperature", [None, 0.7, 1.0])
async def test_only_requests_with_temperature_zero_are_cached(gw, temperature):
    key = (await new_cache_key(gw))["key"]
    for _ in range(2):
        response = await send(gw, key, body(temperature=temperature))
        assert cache_status(response) is None
    assert gw.fake_stats["requests"] == 2
    assert await gw.redis_keys("cache:*") == []


async def test_bypass_skips_the_lookup_and_the_store(gw):
    key = (await new_cache_key(gw))["key"]
    bypass = {"X-Gateway-Cache": "bypass"}
    first = await send(gw, key, headers=bypass)
    assert cache_status(first) == "bypass"
    assert await gw.redis_keys("cache:*") == []

    assert cache_status(await send(gw, key)) == "miss"  # this one is stored
    again = await send(gw, key, headers=bypass)
    assert cache_status(again) == "bypass"  # an entry exists, and it is not used
    assert gw.fake_stats["requests"] == 3
    assert [r.cache_status for r in await gw.usage_rows()] == ["bypass", "miss", "bypass"]


async def test_entries_are_shared_inside_a_team_and_never_across_teams(gw):
    team_a = await gw.create_team("a")
    team_b = await gw.create_team("b")
    a1 = await new_cache_key(gw, team_id=team_a["id"], name="a1")
    a2 = await new_cache_key(gw, team_id=team_a["id"], name="a2")
    b1 = await new_cache_key(gw, team_id=team_b["id"], name="b1")

    assert cache_status(await send(gw, a1["key"])) == "miss"
    assert cache_status(await send(gw, a2["key"])) == "hit"  # same team
    assert cache_status(await send(gw, b1["key"])) == "miss"  # another team
    assert cache_status(await send(gw, b1["key"])) == "hit"
    assert gw.fake_stats["requests"] == 2
    teams = {key.split(":")[1] for key in await gw.redis_keys("cache:*")}
    assert teams == {str(team_a["id"]), str(team_b["id"])}


async def test_an_alias_and_the_real_model_name_share_entries(gw):
    key = (await new_cache_key(gw))["key"]
    assert cache_status(await send(gw, key, body(model="fast"))) == "miss"
    assert cache_status(await send(gw, key, body(model="groq/fast"))) == "hit"
    assert cache_status(await send(gw, key, body(model="groq/smart"))) == "miss"
    assert gw.fake_stats["requests"] == 2


async def test_different_questions_and_histories_never_share_an_entry(gw):
    key = (await new_cache_key(gw))["key"]
    history = [
        {"role": "user", "content": "Hi"},
        {"role": "assistant", "content": "Hello"},
        {"role": "user", "content": "What is 2+2?"},
    ]
    requests = [
        body("What is 2+2?"),
        body("What is 3+3?"),
        body(messages=history),
        body(max_tokens=50),
    ]
    for request_body in requests:
        assert cache_status(await send(gw, key, request_body)) == "miss"
    assert gw.fake_stats["requests"] == 4
    assert len(await gw.redis_keys("cache:*")) == 4


# ---------- streaming ----------


async def test_a_streamed_answer_is_cached_and_replayed_identically(gw):
    gw.set_fake(tokens_out=3)
    created = await new_cache_key(gw)
    request_body = body(stream=True)
    first = await send(gw, created["key"], request_body)
    second = await send(gw, created["key"], request_body)
    assert cache_status(first) == "miss"
    assert cache_status(second) == "hit"
    assert second.headers["content-type"].startswith("text/event-stream")
    assert second.text == first.text
    events, done = sse_events(second.text)
    assert done
    assert len(events) == 6
    assert gw.fake_stats["requests"] == 1

    _, hit = await gw.usage_rows()
    assert (hit.stream, hit.cache_status, hit.cost_micro_usd) == (True, "hit", 0)
    assert hit.saved_micro_usd == 8  # 2 x 1.0 + 3 x 2.0
    assert hit.time_to_first_chunk_ms is not None


async def test_streamed_and_plain_requests_have_separate_entries(gw):
    key = (await new_cache_key(gw))["key"]
    assert cache_status(await send(gw, key, body())) == "miss"
    assert cache_status(await send(gw, key, body(stream=True))) == "miss"
    assert cache_status(await send(gw, key, body())) == "hit"
    assert cache_status(await send(gw, key, body(stream=True))) == "hit"
    assert gw.fake_stats["requests"] == 2


# ---------- what is stored ----------


async def test_the_stored_entry_has_the_answer_but_not_the_prompt_and_it_expires(gw):
    created = await new_cache_key(gw)
    await send(gw, created["key"], body("Vault 123"))
    [redis_key] = await gw.redis_keys("cache:*")
    assert re.fullmatch(rf"cache:{created['team_id']}:[0-9a-f]{{64}}", redis_key)
    raw = await gw.redis.get(redis_key)
    assert "fake fake" in raw
    assert "Vault 123" not in raw
    stored = json.loads(raw)
    assert (stored["v"], stored["stream"], stored["model"]) == (1, False, "groq/fast")
    assert stored["cost_micro_usd"] == 42
    assert 3500 < await gw.redis.ttl(redis_key) <= 3600


async def test_an_answer_from_a_fallback_model_is_not_stored(gw):
    key = (await new_cache_key(gw))["key"]
    gw.set_fake(fail_models={"fast-up": 503})
    response = await send(gw, key)
    assert response.headers["x-gateway-fallback-from"] == "groq/fast"
    assert cache_status(response) == "miss"
    assert await gw.redis_keys("cache:*") == []

    gw.set_fake(fail_models={})
    recovered = await send(gw, key)
    assert cache_status(recovered) == "miss"
    assert "x-gateway-fallback-from" not in recovered.headers
    assert recovered.json()["model"] == "groq/fast"
    assert len(await gw.redis_keys("cache:*")) == 1


@pytest.mark.parametrize("stream", [False, True], ids=["plain", "stream"])
async def test_a_truncated_answer_is_never_stored(gw, stream):
    scripted = ScriptedProvider(finish="length")
    gw.app.state.providers = {**gw.app.state.providers, "groq": scripted}
    key = (await new_cache_key(gw))["key"]
    response = await send(gw, key, body(stream=stream))
    assert response.status_code == 200
    assert cache_status(response) == "miss"
    assert await gw.redis_keys("cache:*") == []


async def test_a_stream_without_usage_is_never_stored(gw):
    scripted = ScriptedProvider(stream_usage=False)
    gw.app.state.providers = {**gw.app.state.providers, "groq": scripted}
    key = (await new_cache_key(gw))["key"]
    await send(gw, key, body(stream=True))
    assert await gw.redis_keys("cache:*") == []


async def test_a_stream_that_breaks_is_never_stored(gw):
    gw.app.state.providers = {**gw.app.state.providers, "groq": DropsMidStream()}
    key = (await new_cache_key(gw))["key"]
    await send(gw, key, body(stream=True))
    assert await gw.redis_keys("cache:*") == []


async def test_a_failed_request_is_never_stored(gw):
    gw.set_fake(fail_models={"lite-up": 503})
    key = (await new_cache_key(gw))["key"]
    response = await send(gw, key, body(model="gemini/lite"))
    assert response.status_code == 502
    assert await gw.redis_keys("cache:*") == []


# ---------- expiry and damage ----------


async def test_entries_expire(gw):
    key = (await new_cache_key(gw))["key"]
    assert cache_status(await send(gw, key)) == "miss"
    [redis_key] = await gw.redis_keys("cache:*")
    await gw.redis.pexpire(redis_key, 50)
    await asyncio.sleep(0.2)
    assert cache_status(await send(gw, key)) == "miss"
    assert gw.fake_stats["requests"] == 2


@pytest.mark.parametrize(
    "damage",
    [
        "not json at all",
        "[]",
        '{"v": 99}',
        json.dumps({"v": 1, "stream": False, "body": {"nonsense": True}}),
    ],
    ids=["garbage", "list", "wrong-version", "wrong-shape"],
)
async def test_a_damaged_entry_is_a_miss_and_is_replaced(gw, damage):
    key = (await new_cache_key(gw))["key"]
    await send(gw, key)
    [redis_key] = await gw.redis_keys("cache:*")
    await gw.redis.set(redis_key, damage)

    assert cache_status(await send(gw, key)) == "miss"
    assert gw.fake_stats["requests"] == 2
    assert cache_status(await send(gw, key)) == "hit"  # the good entry is back


# ---------- limits, tokens and money ----------


async def test_hits_still_count_against_the_request_limit(gw):
    key = (await new_cache_key(gw, rpm_limit=3))["key"]
    first = await send(gw, key)
    second = await send(gw, key)
    third = await send(gw, key)
    assert [cache_status(r) for r in (first, second, third)] == ["miss", "hit", "hit"]
    assert second.headers["x-ratelimit-remaining-requests"] == "1"
    blocked = await send(gw, key)
    assert blocked.status_code == 429
    assert cache_status(blocked) is None


async def test_hits_use_no_tokens_and_no_money(gw):
    created = await new_cache_key(
        gw, token_limit=1000, token_window_minutes=10, monthly_budget_usd=5
    )
    await send(gw, created["key"])
    assert (await spent_micro(gw, created["id"]), await used_tokens(gw, created["id"])) == (42, 22)
    for _ in range(3):
        assert cache_status(await send(gw, created["key"])) == "hit"
    assert (await spent_micro(gw, created["id"]), await used_tokens(gw, created["id"])) == (42, 22)


# ---------- admin ----------


async def test_the_admin_can_switch_caching_on_and_off_per_key(gw):
    created = await gw.create_key()
    assert created["cache_enabled"] is False
    key = created["key"]
    url = f"/admin/keys/{created['id']}"
    assert cache_status(await send(gw, key)) is None

    on = await gw.client.patch(url, json={"cache_enabled": True}, headers=ADMIN)
    assert (on.status_code, on.json()["cache_enabled"]) == (200, True)
    assert cache_status(await send(gw, key)) == "miss"
    assert cache_status(await send(gw, key)) == "hit"

    off = await gw.client.patch(url, json={"cache_enabled": False}, headers=ADMIN)
    assert off.json()["cache_enabled"] is False
    assert cache_status(await send(gw, key)) is None


async def test_cache_enabled_cannot_be_null(gw):
    created = await gw.create_key()
    response = await gw.client.patch(
        f"/admin/keys/{created['id']}", json={"cache_enabled": None}, headers=ADMIN
    )
    assert response.status_code == 400
    assert response.json()["error"]["param"] == "cache_enabled"


async def test_purge_by_team_and_for_everyone(gw):
    team_a = await gw.create_team("a")
    team_b = await gw.create_team("b")
    a = await new_cache_key(gw, team_id=team_a["id"], name="a")
    b = await new_cache_key(gw, team_id=team_b["id"], name="b")
    await send(gw, a["key"])
    await send(gw, b["key"])
    assert len(await gw.redis_keys("cache:*")) == 2
    assert (await gw.client.delete("/admin/cache")).status_code == 401

    purged = await gw.client.delete(f"/admin/cache?team_id={team_a['id']}", headers=ADMIN)
    assert purged.json() == {"deleted": 1}
    assert cache_status(await send(gw, a["key"])) == "miss"  # stored again
    assert cache_status(await send(gw, b["key"])) == "hit"  # untouched

    await gw.redis.set("budget:probe", "1")
    everything = await gw.client.delete("/admin/cache", headers=ADMIN)
    assert everything.json() == {"deleted": 2}
    assert await gw.redis_keys("cache:*") == []
    assert await gw.redis.exists("budget:probe") == 1  # only cache keys are touched


# ---------- failures ----------


async def test_the_cache_never_breaks_a_request_when_redis_is_down(gw):
    key = (await new_cache_key(gw))["key"]
    async with redis_down(gw):
        response = await gw.post_chat(key, body())
    assert response.status_code == 200
    assert cache_status(response) == "miss"
    assert gw.fake_stats["requests"] == 1
    assert await gw.redis_keys("cache:*") == []
