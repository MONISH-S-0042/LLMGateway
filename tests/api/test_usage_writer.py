# tests/api/test_usage_writer.py

import asyncio

from prometheus_client import REGISTRY

from app.usage import UsageRecord, UsageWriter
from tests.api.helpers import ADMIN
from tests.api.support import plain, spent_micro, used_tokens, warm_up


def lost_total() -> float:
    return REGISTRY.get_sample_value("gateway_usage_records_lost_total") or 0.0


def make_record(created: dict, number: int, **overrides) -> UsageRecord:
    values = {
        "key_id": created["id"],
        "team_id": created["team_id"],
        "request_id": f"req_writer_{number:04d}",
        "model": "groq/fast",
        "requested_model": "groq/fast",
        "provider": "groq",
        "upstream_model": "fast-up",
        "stream": False,
        "status": "success",
        "http_status": 200,
        "prompt_tokens": 2,
        "completion_tokens": 20,
        "total_tokens": 22,
        "cost_micro_usd": 42,
        "latency_ms": 5,
    }
    return UsageRecord(**(values | overrides))


async def test_requests_that_finish_together_all_get_a_row(gw):
    key = (await gw.create_key())["key"]
    await warm_up(gw, 20)
    responses = await asyncio.gather(*[gw.post_chat(key, plain()) for _ in range(150)])
    await gw.drain()
    assert all(r.status_code == 200 for r in responses)
    rows = await gw.usage_rows()
    assert len(rows) == 150
    assert {r.request_id for r in rows} == {r.headers["x-request-id"] for r in responses}
    assert gw.app.state.usage_writer.pending == 0


async def test_the_writer_inserts_in_batches_keeps_the_order_and_updates_the_counters(gw):
    created = await gw.create_key(
        token_limit=1_000_000, token_window_minutes=10, monthly_budget_usd=50
    )
    writer = UsageWriter(gw.app, batch_size=100)
    sizes = []
    original = writer._insert

    async def counting(batch):
        sizes.append(len(batch))
        await original(batch)

    writer._insert = counting
    for number in range(250):
        writer.submit(make_record(created, number), 10)
    writer.start()
    await writer.drain()
    await writer.stop()

    assert sizes == [100, 100, 50]
    rows = await gw.usage_rows()
    assert [r.request_id for r in rows] == [f"req_writer_{n:04d}" for n in range(250)]
    assert await spent_micro(gw, created["id"]) == 250 * 42
    assert await used_tokens(gw, created["id"]) == 250 * 22


async def test_a_bad_record_does_not_take_the_rest_of_its_batch_with_it(gw):
    created = await gw.create_key()
    lost_before = lost_total()
    writer = UsageWriter(gw.app)
    for number in range(5):
        # a value too long for its column makes the database refuse that one row
        overrides = {"cache_status": "x" * 40} if number == 2 else {}
        writer.submit(make_record(created, number, **overrides), 360)
    writer.start()
    await writer.drain()
    await writer.stop()

    rows = await gw.usage_rows()
    assert [r.request_id for r in rows] == [
        "req_writer_0000",
        "req_writer_0001",
        "req_writer_0003",
        "req_writer_0004",
    ]
    assert lost_total() - lost_before == 1


async def test_a_full_queue_drops_the_newest_record_and_counts_it(gw):
    created = await gw.create_key()
    lost_before = lost_total()
    writer = UsageWriter(gw.app, max_pending=2)
    for number in range(3):
        writer.submit(make_record(created, number), 360)
    assert writer.pending == 2
    assert lost_total() - lost_before == 1


async def test_stopping_the_writer_writes_what_is_still_queued(gw):
    created = await gw.create_key()
    writer = UsageWriter(gw.app)
    writer.start()
    for number in range(3):
        writer.submit(make_record(created, number), 360)
    await writer.stop()
    assert len(await gw.usage_rows()) == 3


async def test_the_queue_size_is_in_the_metrics(gw):
    response = await gw.client.get("/metrics", headers=ADMIN)
    assert "gateway_usage_queue_size 0.0" in response.text
    assert "gateway_usage_records_lost_total" in response.text
