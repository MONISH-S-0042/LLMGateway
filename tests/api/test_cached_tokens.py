# tests/api/test_cached_tokens.py

import pytest

from tests.api.support import (
    ScriptedProvider,
    body,
    new_cache_key,
    plain,
    send,
    spent_micro,
    usage_with,
)


async def run(gw, details, *, model="groq/fast", stream=False, **key_fields):
    scripted = ScriptedProvider(usage=usage_with(details))
    gw.app.state.providers = {**gw.app.state.providers, "groq": scripted}
    created = await gw.create_key(**key_fields)
    response = await gw.post_chat(created["key"], plain(model=model, stream=stream))
    await gw.drain()
    [row] = await gw.usage_rows()
    return created, response, row


# groq/fast in the test catalog: input 1.0, cached input 0.4, output 2.0 (per million tokens)
@pytest.mark.parametrize(
    ("details", "cached", "cost"),
    [
        ({"cached_tokens": 800}, 800, 540),  # 200 x 1.0 + 800 x 0.4 + 10 x 2.0
        (None, 0, 1020),  # 1000 x 1.0 + 10 x 2.0
        ({"cached_tokens": 0}, 0, 1020),
        ({"cached_tokens": 5000}, 1000, 420),  # more than the prompt: kept within it
        ({"cached_tokens": -5}, 0, 1020),
        ("oops", 0, 1020),
        ({"cached_tokens": "800"}, 0, 1020),
    ],
    ids=["discounted", "absent", "zero", "too-many", "negative", "garbage", "text"],
)
@pytest.mark.parametrize("stream", [False, True], ids=["plain", "stream"])
async def test_the_cost_follows_what_the_provider_reports(gw, details, cached, cost, stream):
    _, response, row = await run(gw, details, stream=stream)
    assert response.status_code == 200
    assert (row.prompt_tokens, row.completion_tokens, row.total_tokens) == (1000, 10, 1010)
    assert row.cached_prompt_tokens == cached
    assert row.cost_micro_usd == cost


async def test_a_model_without_a_cached_price_charges_the_full_input_price(gw):
    _, _, row = await run(gw, {"cached_tokens": 800}, model="groq/smart")
    assert row.cached_prompt_tokens == 800  # still recorded
    assert row.cost_micro_usd == 2040  # 1000 x 2.0 + 10 x 4.0, no discount configured


async def test_the_budget_counts_the_discounted_cost(gw):
    created, _, _ = await run(gw, {"cached_tokens": 800}, monthly_budget_usd=5)
    assert await spent_micro(gw, created["id"]) == 540


async def test_a_gateway_cache_hit_saves_the_discounted_cost(gw):
    scripted = ScriptedProvider(usage=usage_with({"cached_tokens": 800}))
    gw.app.state.providers = {**gw.app.state.providers, "groq": scripted}
    key = (await new_cache_key(gw))["key"]
    await send(gw, key, body())
    await send(gw, key, body())
    miss, hit = await gw.usage_rows()
    assert (miss.cost_micro_usd, miss.cached_prompt_tokens) == (540, 800)
    assert (hit.cost_micro_usd, hit.saved_micro_usd, hit.cached_prompt_tokens) == (0, 540, 0)
