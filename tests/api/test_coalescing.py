# tests/api/test_coalescing.py

import asyncio
from collections import Counter

import pytest

from app.config import get_settings
from tests.api.support import Crashes, body, new_cache_key, warm_up


async def burst(gw, key: str, count: int, request_body: dict | None = None):
    request_body = body() if request_body is None else request_body
    await warm_up(gw)  # connections first, so the requests really overlap
    responses = await asyncio.gather(*[gw.post_chat(key, request_body) for _ in range(count)])
    await gw.drain()
    return responses


def statuses(responses) -> list[str | None]:
    return sorted(r.headers.get("x-gateway-cache") or "" for r in responses)


async def test_identical_simultaneous_requests_share_one_provider_call(gw):
    gw.set_fake(latency_ms=800)
    created = await new_cache_key(gw)
    responses = await burst(gw, created["key"], 5)
    assert [r.status_code for r in responses] == [200] * 5
    assert statuses(responses) == ["coalesced"] * 4 + ["miss"]
    assert gw.fake_stats["requests"] == 1
    assert len({r.json()["id"] for r in responses}) == 1
    assert all(r.json()["choices"] == responses[0].json()["choices"] for r in responses)

    rows = await gw.usage_rows()
    assert Counter(r.cache_status for r in rows) == {"miss": 1, "coalesced": 4}
    for row in rows:
        expected = (0, 42) if row.cache_status == "coalesced" else (42, 0)
        assert (row.cost_micro_usd, row.saved_micro_usd) == expected
    assert len(gw.app.state.inflight) == 0


async def test_streamed_followers_are_replayed_the_leaders_stream(gw):
    gw.set_fake(tokens_out=3, stream_delay_ms=200)
    created = await new_cache_key(gw)
    responses = await burst(gw, created["key"], 3, body(stream=True))
    assert statuses(responses) == ["coalesced", "coalesced", "miss"]
    assert len({r.text for r in responses}) == 1
    assert gw.fake_stats["requests"] == 1
    rows = await gw.usage_rows()
    assert Counter(r.cache_status for r in rows) == {"miss": 1, "coalesced": 2}
    assert all(r.stream for r in rows)


@pytest.mark.parametrize(
    ("cache_enabled", "request_body"),
    [(False, body()), (True, body(temperature=None)), (True, body(temperature=0.7))],
    ids=["key-without-cache", "no-temperature", "temperature-0.7"],
)
async def test_requests_that_are_not_cacheable_are_never_coalesced(gw, cache_enabled, request_body):
    gw.set_fake(latency_ms=500)
    key = (await gw.create_key(cache_enabled=cache_enabled))["key"]
    responses = await burst(gw, key, 3, request_body)
    assert all("x-gateway-cache" not in r.headers for r in responses)
    assert gw.fake_stats["requests"] == 3


async def test_teams_never_share_a_slot(gw):
    gw.set_fake(latency_ms=500)
    team_a = await gw.create_team("a")
    team_b = await gw.create_team("b")
    a = await new_cache_key(gw, team_id=team_a["id"], name="a")
    b = await new_cache_key(gw, team_id=team_b["id"], name="b")
    await warm_up(gw)
    responses = await asyncio.gather(gw.post_chat(a["key"], body()), gw.post_chat(b["key"], body()))
    await gw.drain()
    assert statuses(responses) == ["miss", "miss"]
    assert gw.fake_stats["requests"] == 2


async def test_followers_of_a_failed_leader_make_their_own_attempts(gw):
    gw.set_fake(latency_ms=500, fail_models={"fast-up": 400})
    created = await new_cache_key(gw)
    responses = await burst(gw, created["key"], 4)
    assert [r.status_code for r in responses] == [400] * 4
    assert gw.fake_stats["requests"] == 4  # nobody was left waiting, nobody got a wrong answer
    assert len(gw.app.state.inflight) == 0
    assert await gw.redis_keys("cache:*") == []


async def test_the_slot_is_released_when_the_leader_crashes(gw):
    gw.app.state.providers = {**gw.app.state.providers, "groq": Crashes()}
    created = await new_cache_key(gw, allowed_models=["groq/fast"])
    try:
        response = await gw.post_chat(created["key"], body())
        assert response.status_code == 500
    except RuntimeError:
        pass  # depending on the test client setup, server errors are re-raised here
    await gw.drain()
    assert len(gw.app.state.inflight) == 0


async def test_a_follower_gives_up_waiting_and_goes_on_by_itself(gw, monkeypatch):
    monkeypatch.setattr(get_settings(), "coalesce_wait_seconds", 1)
    gw.set_fake(latency_ms=1500)
    created = await new_cache_key(gw)
    responses = await burst(gw, created["key"], 2)
    assert [r.status_code for r in responses] == [200, 200]
    assert statuses(responses) == ["miss", "miss"]  # the follower timed out and made its own call
    assert gw.fake_stats["requests"] == 2
    assert len(gw.app.state.inflight) == 0
