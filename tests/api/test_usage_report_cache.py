# tests/api/test_usage_report_cache.py

import pytest

from tests.api.helpers import ADMIN
from tests.api.support import ScriptedProvider, new_cache_key, plain, send, usage_with

NEW_FIELDS = (
    "cache_hits",
    "cache_misses",
    "idempotent_replays",
    "saved_micro_usd",
    "cached_prompt_tokens",
)


async def report(gw, query: str = "") -> dict:
    await gw.drain()
    response = await gw.client.get(f"/admin/usage{query}", headers=ADMIN)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
async def traffic(gw):
    # six requests, 42 micro-dollars each when they reach the provider:
    # miss, hit, hit, bypass, plain request with an idempotency key, and its replay
    created = await new_cache_key(gw)
    key = created["key"]
    assert (await send(gw, key)).headers["x-gateway-cache"] == "miss"
    for _ in range(2):
        assert (await send(gw, key)).headers["x-gateway-cache"] == "hit"
    await send(gw, key, headers={"X-Gateway-Cache": "bypass"})
    idem = {"Idempotency-Key": "report-1"}
    await send(gw, key, plain(), idem)
    replay = await send(gw, key, plain(), idem)
    assert replay.headers["idempotent-replayed"] == "true"
    return created


async def test_totals_show_the_cache_figures(gw, traffic):
    totals = (await report(gw))["totals"]
    assert totals["requests"] == 6
    assert (totals["cache_hits"], totals["cache_misses"], totals["idempotent_replays"]) == (2, 1, 1)
    assert totals["cost_micro_usd"] == 126  # miss, bypass and the plain request
    assert totals["saved_micro_usd"] == 126  # two hits and one replay, 42 each
    assert totals["saved_usd"] == pytest.approx(0.000126)
    assert totals["cached_prompt_tokens"] == 0


async def test_groups_carry_the_same_figures(gw, traffic):
    groups = (await report(gw, "?group_by=model"))["groups"]
    assert [g["group"] for g in groups] == ["groq/fast"]
    group = groups[0]
    assert (group["cache_hits"], group["cache_misses"], group["idempotent_replays"]) == (2, 1, 1)
    assert group["saved_micro_usd"] == 126


@pytest.mark.parametrize("group_by", ["model", "team", "key", "day"])
async def test_the_groups_add_up_to_the_totals(gw, traffic, group_by):
    body = await report(gw, f"?group_by={group_by}")
    for field in NEW_FIELDS:
        assert sum(g[field] for g in body["groups"]) == body["totals"][field]


async def test_coalesced_requests_count_as_cache_hits(gw, traffic):
    await gw.sql("update usage_logs set cache_status = 'coalesced' where cache_status = 'hit'")
    totals = (await report(gw))["totals"]
    assert (totals["cache_hits"], totals["cache_misses"]) == (2, 1)


async def test_other_teams_and_empty_periods_show_zeros(gw, traffic):
    other = await gw.create_team("quiet")
    for query in (
        f"?team_id={other['id']}",
        "?since=2000-01-01T00:00:00Z&until=2000-02-01T00:00:00Z",
    ):
        totals = (await report(gw, query))["totals"]
        assert all(totals[field] == 0 for field in NEW_FIELDS)
        assert totals["saved_usd"] == 0


async def test_provider_cached_tokens_are_reported(gw):
    scripted = ScriptedProvider(usage=usage_with({"cached_tokens": 800}))
    gw.app.state.providers = {**gw.app.state.providers, "groq": scripted}
    key = (await gw.create_key())["key"]
    await gw.chat_settled(key)
    totals = (await report(gw))["totals"]
    assert totals["cached_prompt_tokens"] == 800
    assert totals["cost_micro_usd"] == 540  # 200 x 1.0 + 800 x 0.4 + 10 x 2.0
    assert totals["cache_hits"] == 0
