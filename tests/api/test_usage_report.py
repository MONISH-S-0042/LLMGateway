# tests/api/test_usage_report.py

from datetime import UTC, datetime

import pytest

from tests.api.helpers import ADMIN


async def report(gw, query: str = "") -> dict:
    await gw.drain()
    response = await gw.client.get(f"/admin/usage{query}", headers=ADMIN)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
async def traffic(gw):
    # team a (key a1): 3 x groq/fast and 1 x groq/smart; team b (key b1): 1 success and 1 failure
    team_a = await gw.create_team("a")
    team_b = await gw.create_team("b")
    a1 = await gw.create_key(team_id=team_a["id"], name="a1")
    b1 = await gw.create_key(team_id=team_b["id"], name="b1")
    for _ in range(3):
        assert (await gw.chat(a1["key"], model="groq/fast")).status_code == 200
    assert (await gw.chat(a1["key"], model="groq/smart")).status_code == 200
    assert (await gw.chat(b1["key"], model="gemini/lite")).status_code == 200
    gw.set_fake(fail_models={"lite-up": 400})
    assert (await gw.chat(b1["key"], model="gemini/lite")).status_code == 400
    gw.set_fake(fail_models={})
    return {"a1": a1, "b1": b1}


async def test_totals(gw, traffic):
    totals = (await report(gw))["totals"]
    assert totals["requests"] == 6
    assert totals["errors"] == 1
    assert (totals["prompt_tokens"], totals["completion_tokens"], totals["total_tokens"]) == (
        10,
        100,
        110,
    )
    assert totals["cost_micro_usd"] == 231  # 126 + 84 + 21
    assert totals["cost_usd"] == pytest.approx(0.000231)
    assert totals["avg_latency_ms"] >= 0


async def test_grouped_by_model_most_expensive_first(gw, traffic):
    body = await report(gw)
    assert body["group_by"] == "model"
    groups = body["groups"]
    assert [g["group"] for g in groups] == ["groq/fast", "groq/smart", "gemini/lite"]
    by_name = {g["group"]: g for g in groups}
    assert (by_name["groq/fast"]["requests"], by_name["groq/fast"]["cost_micro_usd"]) == (3, 126)
    assert (by_name["groq/smart"]["requests"], by_name["groq/smart"]["cost_micro_usd"]) == (1, 84)
    lite = by_name["gemini/lite"]
    assert (lite["requests"], lite["errors"], lite["total_tokens"], lite["cost_micro_usd"]) == (
        2,
        1,
        22,
        21,
    )


@pytest.mark.parametrize("group_by", ["team", "key"])
async def test_grouped_by_team_or_key(gw, traffic, group_by):
    groups = (await report(gw, f"?group_by={group_by}"))["groups"]
    assert [g["group"] for g in groups] == ["1", "2"]  # ids, most expensive first
    first, second = groups
    assert (first["requests"], first["errors"], first["cost_micro_usd"]) == (4, 0, 210)
    assert (second["requests"], second["errors"], second["cost_micro_usd"]) == (2, 1, 21)


async def test_grouped_by_day(gw, traffic):
    groups = (await report(gw, "?group_by=day"))["groups"]
    assert [g["group"] for g in groups] == [datetime.now(UTC).date().isoformat()]
    assert groups[0]["requests"] == 6


@pytest.mark.parametrize("group_by", ["model", "team", "key", "day"])
async def test_the_groups_add_up_to_the_totals(gw, traffic, group_by):
    body = await report(gw, f"?group_by={group_by}")
    for field in ("requests", "errors", "total_tokens", "cost_micro_usd"):
        assert sum(g[field] for g in body["groups"]) == body["totals"][field]


async def test_filter_by_key(gw, traffic):
    totals = (await report(gw, f"?key_id={traffic['b1']['id']}"))["totals"]
    assert (totals["requests"], totals["errors"], totals["cost_micro_usd"]) == (2, 1, 21)


async def test_filter_by_team_and_group(gw, traffic):
    body = await report(gw, f"?team_id={traffic['a1']['team_id']}&group_by=model")
    assert [g["group"] for g in body["groups"]] == ["groq/fast", "groq/smart"]
    assert body["totals"]["requests"] == 4


async def test_an_empty_period_gives_zeros(gw, traffic):
    body = await report(gw, "?since=2000-01-01T00:00:00Z&until=2000-02-01T00:00:00Z")
    assert body["groups"] == []
    assert body["totals"]["requests"] == 0
    assert body["totals"]["cost_micro_usd"] == 0
    assert body["totals"]["avg_latency_ms"] is None


async def test_dates_without_a_time_zone_are_taken_as_utc(gw, traffic):
    body = await report(gw, "?since=2000-01-01T00:00:00&until=2000-02-01T00:00:00")
    assert body["since"].startswith("2000-01-01T00:00:00")
    assert body["since"].endswith(("Z", "+00:00"))
    assert body["totals"]["requests"] == 0


async def test_the_default_period_is_this_month(gw, traffic):
    body = await report(gw)
    since = datetime.fromisoformat(body["since"])
    assert (since.day, since.hour, since.minute) == (1, 0, 0)


async def test_since_must_be_before_until(gw):
    query = "?since=2026-02-01T00:00:00Z&until=2026-01-01T00:00:00Z"
    response = await gw.client.get(f"/admin/usage{query}", headers=ADMIN)
    assert response.status_code == 400
    assert response.json()["error"]["param"] == "since"


async def test_an_unknown_grouping_is_rejected(gw):
    response = await gw.client.get("/admin/usage?group_by=banana", headers=ADMIN)
    assert response.status_code == 400
    assert response.json()["error"]["param"].endswith("group_by")
