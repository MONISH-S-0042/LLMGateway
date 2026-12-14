# tests/api/test_routing_and_resilience.py

import pytest

from tests.api.helpers import FlakyThenOk, sse_events

IMAGE = [
    {"type": "text", "text": "what is this?"},
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
]


async def new_key(gw, **fields) -> str:
    return (await gw.create_key(**fields))["key"]


# ---------- retries (with a stand-in provider that fails on purpose) ----------


async def test_a_transient_failure_is_retried_until_it_works(gw):
    flaky = FlakyThenOk(failures=2)
    gw.app.state.providers = {**gw.app.state.providers, "groq": flaky}
    response = await gw.chat(await new_key(gw))
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "stub answer"
    assert flaky.calls == 3  # two failures, then the success
    [row] = await gw.usage_rows()
    assert (row.status, row.model) == ("success", "groq/fast")
    assert (row.total_tokens, row.cost_micro_usd) == (5, 8)  # 2 x 1.0 + 3 x 2.0


async def test_retries_give_up_after_three_attempts(gw):
    flaky = FlakyThenOk(failures=10)
    gw.app.state.providers = {**gw.app.state.providers, "groq": flaky}
    key = await new_key(gw, allowed_models=["groq/fast"])  # no fallback models are allowed
    response = await gw.chat(key)
    assert response.status_code == 502
    assert flaky.calls == 3


# ---------- fallbacks ----------


async def test_the_next_model_answers_when_the_first_keeps_failing(gw):
    gw.set_fake(fail_models={"fast-up": 503})
    response = await gw.chat(await new_key(gw))
    assert response.status_code == 200
    assert response.json()["model"] == "groq/smart"  # the response names the model that answered
    assert response.headers["x-gateway-served-model"] == "groq/smart"
    assert response.headers["x-gateway-fallback-from"] == "groq/fast"
    assert gw.fake_stats["model:fast-up"] == 3  # three attempts first
    assert gw.fake_stats["model:smart-up"] == 1
    [row] = await gw.usage_rows()
    assert (row.model, row.requested_model, row.status) == ("groq/smart", "groq/fast", "success")
    assert row.cost_micro_usd == 84  # priced as the model that answered: 2 x 2.0 + 20 x 4.0


async def test_the_chain_continues_to_the_other_provider(gw):
    gw.set_fake(fail_models={"fast-up": 503, "smart-up": 503})
    response = await gw.chat(await new_key(gw))
    assert response.json()["model"] == "gemini/lite"
    assert [gw.fake_stats[f"model:{m}"] for m in ("fast-up", "smart-up", "lite-up")] == [3, 3, 1]
    [row] = await gw.usage_rows()
    assert row.provider == "gemini"
    assert row.cost_micro_usd == 21  # 2 x 0.5 + 20 x 1.0


async def test_when_every_model_fails_the_first_error_is_returned(gw):
    gw.set_fake(fail_models={"fast-up": 503, "smart-up": 503, "lite-up": 503})
    response = await gw.chat(await new_key(gw))
    assert response.status_code == 502
    assert response.json()["error"]["message"] == "Groq error 503"  # about the model asked for
    assert gw.fake_stats["requests"] == 9
    [row] = await gw.usage_rows()
    assert (row.status, row.http_status, row.model) == ("error", 502, "groq/fast")


@pytest.mark.parametrize("status", [429, 401, 404])
async def test_a_provider_rate_limit_or_rejection_falls_back_without_retrying(gw, status):
    gw.set_fake(fail_models={"fast-up": status})
    response = await gw.chat(await new_key(gw))
    assert response.status_code == 200
    assert response.json()["model"] == "groq/smart"
    assert gw.fake_stats["model:fast-up"] == 1  # these are not retried


async def test_a_bad_request_is_not_sent_to_other_models(gw):
    gw.set_fake(fail_models={"fast-up": 400})
    response = await gw.chat(await new_key(gw))
    assert response.status_code == 400
    assert gw.fake_stats["requests"] == 1


async def test_a_restricted_key_is_never_moved_to_another_model(gw):
    gw.set_fake(fail_models={"fast-up": 503})
    key = await new_key(gw, allowed_models=["groq/fast"])
    response = await gw.chat(key)
    assert response.status_code == 502
    assert gw.fake_stats["model:fast-up"] == 3
    assert gw.fake_stats["requests"] == 3  # no other model was contacted


async def test_a_streamed_request_falls_back_too(gw):
    gw.set_fake(fail_models={"fast-up": 503}, tokens_out=3)
    response = await gw.chat(await new_key(gw), stream=True)
    assert response.status_code == 200
    assert response.headers["x-gateway-fallback-from"] == "groq/fast"
    events, done = sse_events(response.text)
    assert done
    assert {event["model"] for event in events} == {"groq/smart"}
    [row] = await gw.usage_rows()
    assert (row.stream, row.model, row.requested_model) == (True, "groq/smart", "groq/fast")


# ---------- the circuit breaker (real Redis) ----------


async def trip_the_breaker(gw, key):
    gw.set_fake(fail_models={"lite-up": 503})
    for _ in range(5):  # five requests that each used up their retries
        assert (await gw.chat(key, model="gemini/lite")).status_code == 502


async def test_the_circuit_opens_and_the_model_is_skipped(gw):
    key = await new_key(gw)
    await trip_the_breaker(gw, key)
    assert gw.fake_stats["model:lite-up"] == 15  # 5 requests x 3 attempts
    assert await gw.app.state.redis.exists("cb:gemini/lite:open") == 1

    response = await gw.chat(key, model="gemini/lite")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "models_unavailable"
    assert response.headers["retry-after"] == "30"
    assert gw.fake_stats["model:lite-up"] == 15  # not contacted at all


async def test_a_successful_probe_closes_the_circuit(gw):
    redis = gw.app.state.redis
    key = await new_key(gw)
    await trip_the_breaker(gw, key)
    await redis.delete("cb:gemini/lite:open")  # pretend the cool-down is over
    gw.set_fake(fail_models={})  # and the model has recovered

    assert (await gw.chat(key, model="gemini/lite")).status_code == 200  # the probe
    keys = ("cb:gemini/lite:fails", "cb:gemini/lite:open", "cb:gemini/lite:probe")
    assert await redis.exists(*keys) == 0  # the breaker is fully closed again
    assert (await gw.chat(key, model="gemini/lite")).status_code == 200


async def test_a_failed_probe_opens_the_circuit_again(gw):
    redis = gw.app.state.redis
    key = await new_key(gw)
    await trip_the_breaker(gw, key)
    await redis.delete("cb:gemini/lite:open")  # the cool-down is over, the model is still down

    assert (await gw.chat(key, model="gemini/lite")).status_code == 502  # the probe fails
    assert gw.fake_stats["model:lite-up"] == 18  # it was really tried, three times
    assert await redis.exists("cb:gemini/lite:open") == 1
    assert (await gw.chat(key, model="gemini/lite")).status_code == 503


async def test_an_open_circuit_sends_traffic_straight_to_the_fallback(gw):
    gw.set_fake(fail_models={"fast-up": 503})
    key = await new_key(gw)
    for _ in range(5):
        assert (await gw.chat(key)).status_code == 200  # each served by groq/smart
    assert gw.fake_stats["model:fast-up"] == 15

    for _ in range(3):
        response = await gw.chat(key)
        assert response.status_code == 200
        assert response.headers["x-gateway-served-model"] == "groq/smart"
    assert gw.fake_stats["model:fast-up"] == 15  # skipped: no extra attempts
    assert gw.fake_stats["model:smart-up"] == 8


# ---------- aliases ----------


async def test_an_alias_is_replaced_by_its_model(gw):
    response = await gw.chat(await new_key(gw), model="fast")
    assert response.status_code == 200
    assert response.json()["model"] == "groq/fast"
    [row] = await gw.usage_rows()
    assert (row.model, row.requested_model) == ("groq/fast", "fast")


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("a short question", "groq/fast"),
        ("x" * 400, "groq/fast"),  # exactly 100 estimated tokens is not over 100
        ("x" * 404, "groq/smart"),
        (IMAGE, "gemini/big"),
    ],
    ids=["short", "boundary", "long", "image"],
)
async def test_auto_chooses_a_model_from_the_request(gw, content, expected):
    response = await gw.chat(await new_key(gw), model="auto", content=content)
    assert response.status_code == 200
    assert response.json()["model"] == expected
    [row] = await gw.usage_rows()
    assert (row.model, row.requested_model) == (expected, "auto")


async def test_auto_never_picks_a_model_the_key_may_not_use(gw):
    key = await new_key(gw, allowed_models=["groq/fast"])
    response = await gw.chat(key, model="auto", content=IMAGE)  # the rule says gemini/big
    assert response.status_code == 200
    assert response.json()["model"] == "groq/fast"  # so the default is used


async def test_an_alias_with_no_allowed_model_is_a_403(gw):
    key = await new_key(gw, allowed_models=["groq/smart"])
    response = await gw.chat(key, model="fast")  # fast resolves only to groq/fast
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "permission_denied"
    assert gw.fake_stats["requests"] == 0


async def test_an_aliased_request_can_fall_back_and_reports_the_resolved_model(gw):
    gw.set_fake(fail_models={"fast-up": 503})
    response = await gw.chat(await new_key(gw), model="auto")
    assert response.json()["model"] == "groq/smart"
    assert response.headers["x-gateway-fallback-from"] == "groq/fast"  # not "auto"
    [row] = await gw.usage_rows()
    assert (row.model, row.requested_model) == ("groq/smart", "auto")
