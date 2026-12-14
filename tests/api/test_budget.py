# tests/api/test_budget.py

from datetime import UTC, datetime

from tests.api.helpers import ADMIN


def month_key(key_id: int) -> str:
    return f"budget:{key_id}:{datetime.now(UTC):%Y-%m}"


async def spent_in_redis(gw, key_id: int) -> int:
    return int(await gw.redis.get(month_key(key_id)) or 0)


async def spent_in_postgres(gw, key_id: int) -> int:
    total = await gw.scalar(
        "select coalesce(sum(cost_micro_usd), 0) from usage_logs where key_id = :id", id=key_id
    )
    return int(total)


async def test_a_key_is_blocked_once_its_budget_is_used_up(gw):
    created = await gw.create_key(monthly_budget_usd=0.0001)  # 100 micro-dollars
    assert created["monthly_budget_micro_usd"] == 100
    statuses = [(await gw.chat_settled(created["key"])).status_code for _ in range(3)]
    assert statuses == [200, 200, 200]  # spent 0, 42 and 84 when checked: each under 100
    assert await spent_in_redis(gw, created["id"]) == 126

    blocked = await gw.chat_settled(created["key"])
    assert blocked.status_code == 429
    error = blocked.json()["error"]
    assert (error["type"], error["code"]) == ("insufficient_quota", "budget_exceeded")
    assert "Monthly budget" in error["message"]
    assert "retry-after" not in blocked.headers  # it resets next month, not in seconds
    assert gw.fake_stats["requests"] == 3

    last = (await gw.usage_rows())[-1]
    assert (last.http_status, last.error_code, last.cost_micro_usd) == (429, "budget_exceeded", 0)


async def test_the_redis_counter_matches_the_usage_log(gw):
    created = await gw.create_key(monthly_budget_usd=5)
    for _ in range(4):
        await gw.chat_settled(created["key"])
    assert await spent_in_redis(gw, created["id"]) == 168  # 4 x 42
    assert await spent_in_postgres(gw, created["id"]) == 168


async def test_the_budget_survives_losing_redis(gw):
    created = await gw.create_key(monthly_budget_usd=0.0001)
    for _ in range(3):
        await gw.chat_settled(created["key"])  # 126 spent, over the budget of 100
    await gw.redis.flushdb()  # Redis forgets everything
    blocked = await gw.chat_settled(created["key"])
    assert blocked.status_code == 429  # the counter was rebuilt from the usage log
    assert await spent_in_redis(gw, created["id"]) == 126


async def test_a_rebuild_in_the_middle_does_not_count_a_request_twice(gw):
    created = await gw.create_key(monthly_budget_usd=5)
    for _ in range(2):
        await gw.chat_settled(created["key"])
    await gw.redis.flushdb()
    assert (await gw.chat_settled(created["key"])).status_code == 200  # rebuilt as 84, then +42
    assert await spent_in_redis(gw, created["id"]) == 126
    assert await spent_in_postgres(gw, created["id"]) == 126


async def test_the_budget_counts_the_model_that_answered(gw):
    gw.set_fake(fail_models={"fast-up": 503})  # groq/fast fails, groq/smart answers
    created = await gw.create_key(monthly_budget_usd=5)
    await gw.chat_settled(created["key"])
    assert await spent_in_redis(gw, created["id"]) == 84  # priced as groq/smart


async def test_streamed_requests_are_billed(gw):
    gw.set_fake(tokens_out=3)
    created = await gw.create_key(monthly_budget_usd=5)
    await gw.chat_settled(created["key"], stream=True)
    assert await spent_in_redis(gw, created["id"]) == 8  # 2 x 1.0 + 3 x 2.0


async def test_failed_requests_cost_nothing(gw):
    gw.set_fake(fail_models={"lite-up": 503})
    created = await gw.create_key(monthly_budget_usd=5)
    response = await gw.chat_settled(created["key"], model="gemini/lite")
    assert response.status_code == 502
    assert await spent_in_redis(gw, created["id"]) == 0


async def test_spending_is_tracked_even_without_a_budget(gw):
    created = await gw.create_key()  # no budget
    await gw.chat_settled(created["key"])
    assert await spent_in_redis(gw, created["id"]) == 42  # so adding a budget later starts right


async def test_budgets_are_separate_per_key(gw):
    first = await gw.create_key(monthly_budget_usd=0.0001)
    second = await gw.create_key(monthly_budget_usd=0.0001, name="second")
    for _ in range(3):
        await gw.chat_settled(first["key"])
    assert (await gw.chat_settled(first["key"])).status_code == 429
    assert (await gw.chat_settled(second["key"])).status_code == 200


async def test_changing_the_budget_takes_effect_at_once(gw):
    created = await gw.create_key(monthly_budget_usd=0.0001)
    for _ in range(3):
        await gw.chat_settled(created["key"])
    assert (await gw.chat_settled(created["key"])).status_code == 429
    patched = await gw.client.patch(
        f"/admin/keys/{created['id']}", json={"monthly_budget_usd": 5}, headers=ADMIN
    )
    assert patched.status_code == 200
    assert (
        await gw.chat_settled(created["key"])
    ).status_code == 200  # same spending, bigger budget
