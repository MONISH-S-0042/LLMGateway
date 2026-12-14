# tests/api/test_chat.py

import pytest

from tests.api.helpers import DropsMidStream, sse_events

# ---------- a normal request ----------


async def test_a_normal_request_is_answered(gw):
    key = (await gw.create_key())["key"]
    response = await gw.chat(key)
    assert response.status_code == 200
    body = response.json()
    assert body["model"] == "groq/fast"
    assert body["choices"][0]["message"]["content"].split() == ["fake"] * 20
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["usage"] == {"prompt_tokens": 2, "completion_tokens": 20, "total_tokens": 22}
    assert response.headers["x-request-id"].startswith("req_")
    assert "x-gateway-served-model" not in response.headers  # no fallback happened
    assert not any(name.startswith("x-ratelimit") for name in response.headers)  # no limits set
    assert gw.fake_stats["model:fast-up"] == 1  # the provider got its own name for the model


async def test_the_request_is_recorded_with_tokens_and_cost(gw):
    created = await gw.create_key()
    response = await gw.chat(created["key"])
    [row] = await gw.usage_rows()
    assert (row.status, row.http_status, row.error_code) == ("success", 200, None)
    assert (row.model, row.requested_model) == ("groq/fast", "groq/fast")
    assert (row.provider, row.upstream_model) == ("groq", "fast-up")
    assert row.stream is False
    assert (row.prompt_tokens, row.completion_tokens, row.total_tokens) == (2, 20, 22)
    assert row.cost_micro_usd == 42  # 2 x 1.0 + 20 x 2.0
    assert (row.key_id, row.team_id) == (created["id"], created["team_id"])
    assert row.request_id == response.headers["x-request-id"]
    assert row.latency_ms >= 0
    assert row.time_to_first_chunk_ms is None  # only streamed requests have one


async def test_thinking_tokens_are_billed_as_output(gw):
    gw.set_fake(reasoning_tokens=500)  # the total grows, the completion count does not
    key = (await gw.create_key())["key"]
    await gw.chat(key)
    [row] = await gw.usage_rows()
    assert (row.prompt_tokens, row.completion_tokens, row.total_tokens) == (2, 20, 522)
    assert row.cost_micro_usd == 1042  # 2 x 1.0 + (522 - 2) x 2.0


# ---------- requests that are refused before a provider is involved ----------


@pytest.mark.parametrize(
    ("changes", "param"),
    [
        ({"temperature": 5}, "temperature"),
        ({"max_tokens": 0}, "max_tokens"),
        ({"messages": []}, "messages"),
    ],
)
async def test_an_invalid_body_is_a_400_and_costs_nothing(gw, changes, param):
    key = (await gw.create_key())["key"]
    body = {"model": "groq/fast", "messages": [{"role": "user", "content": "hi"}]} | changes
    response = await gw.client.post(
        "/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {key}"}
    )
    assert response.status_code == 400
    assert response.json()["error"]["param"] == param
    assert gw.fake_stats["requests"] == 0
    assert await gw.usage_rows() == []  # the route never ran, so there is no record


async def test_an_unknown_model_is_a_404_and_is_recorded(gw):
    key = (await gw.create_key())["key"]
    response = await gw.chat(key, model="nope")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"
    assert gw.fake_stats["requests"] == 0
    [row] = await gw.usage_rows()
    assert (row.status, row.http_status, row.error_code) == ("error", 404, "model_not_found")
    assert (row.model, row.requested_model, row.provider) == ("nope", "nope", None)
    assert row.cost_micro_usd == 0


async def test_a_model_whose_provider_is_not_registered_is_not_available(gw):
    gw.app.state.providers = {"groq": gw.app.state.providers["groq"]}
    key = (await gw.create_key())["key"]
    response = await gw.chat(key, model="gemini/lite")
    assert response.status_code == 404
    assert "not available" in response.json()["error"]["message"]


# ---------- provider errors ----------


async def test_a_provider_that_keeps_failing_is_retried_and_then_a_502(gw):
    gw.set_fake(fail_models={"lite-up": 503})
    key = (await gw.create_key())["key"]
    response = await gw.chat(key, model="gemini/lite")  # this model has no fallbacks
    assert response.status_code == 502
    error = response.json()["error"]
    assert (error["code"], error["message"]) == ("provider_error", "Gemini error 503")
    assert gw.fake_stats["model:lite-up"] == 3  # three attempts
    [row] = await gw.usage_rows()
    assert (row.status, row.http_status, row.error_code) == ("error", 502, "provider_error")
    assert row.model == "gemini/lite"


async def test_the_providers_own_rate_limit_is_passed_on_as_a_429(gw):
    gw.set_fake(fail_models={"lite-up": 429})
    key = (await gw.create_key())["key"]
    response = await gw.chat(key, model="gemini/lite")
    assert response.status_code == 429
    error = response.json()["error"]
    assert error["code"] == "provider_rate_limited"  # not our own rate limit
    assert error["message"] == "Gemini rate limit: Simulated failure (429)"
    assert gw.fake_stats["model:lite-up"] == 1  # a rate limit is not retried


async def test_a_bad_request_is_a_400_and_is_not_retried(gw):
    gw.set_fake(fail_models={"lite-up": 400})
    key = (await gw.create_key())["key"]
    response = await gw.chat(key, model="gemini/lite")
    assert response.status_code == 400
    assert response.json()["error"]["message"] == "Simulated failure (400)"
    assert gw.fake_stats["requests"] == 1


# ---------- streaming ----------


async def test_a_streamed_answer(gw):
    gw.set_fake(tokens_out=3)
    created = await gw.create_key()
    response = await gw.chat(created["key"], stream=True)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"

    events, done = sse_events(response.text)
    assert done  # the gateway ends the stream with [DONE]
    assert len(events) == 6  # role, three words, the stop chunk, the usage chunk
    assert {event["model"] for event in events} == {"groq/fast"}
    words = [e["choices"][0]["delta"].get("content") for e in events if e["choices"]]
    assert "".join(w for w in words if w) == "fake fake fake "
    assert events[-2]["choices"][0]["finish_reason"] == "stop"
    assert events[-1]["choices"] == []
    assert events[-1]["usage"] == {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}


async def test_a_streamed_request_is_recorded_with_usage_from_the_last_chunk(gw):
    gw.set_fake(tokens_out=3)
    created = await gw.create_key()
    response = await gw.chat(created["key"], stream=True)
    [row] = await gw.usage_rows()
    assert (row.stream, row.status, row.http_status) == (True, "success", 200)
    assert (row.prompt_tokens, row.completion_tokens, row.total_tokens) == (2, 3, 5)
    assert row.cost_micro_usd == 8  # 2 x 1.0 + 3 x 2.0
    assert row.request_id == response.headers["x-request-id"]
    assert row.time_to_first_chunk_ms is not None
    assert row.time_to_first_chunk_ms <= row.latency_ms


async def test_a_failure_before_the_first_chunk_is_a_normal_http_error(gw):
    gw.set_fake(fail_models={"lite-up": 429})
    key = (await gw.create_key())["key"]
    response = await gw.chat(key, model="gemini/lite", stream=True)
    assert response.status_code == 429  # a real status code, not a broken stream
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error"]["code"] == "provider_rate_limited"
    [row] = await gw.usage_rows()
    assert (row.stream, row.status, row.http_status) == (True, "error", 429)


async def test_an_error_in_the_middle_of_a_stream_becomes_an_error_event(gw):
    gw.app.state.providers = {**gw.app.state.providers, "groq": DropsMidStream()}
    key = (await gw.create_key())["key"]
    response = await gw.chat(key, stream=True)
    assert response.status_code == 200  # the status was already sent before the failure
    events, done = sse_events(response.text)
    assert events[0]["choices"][0]["delta"]["content"] == "Hel"
    assert events[1]["error"]["code"] == "provider_error"
    assert events[1]["error"]["message"] == "Lost connection to Groq"
    assert done  # the stream still ends properly
    [row] = await gw.usage_rows()
    assert (row.status, row.http_status, row.error_code) == ("error", 200, "provider_error")
    assert row.prompt_tokens is None
    assert row.cost_micro_usd == 0
    assert row.time_to_first_chunk_ms is not None
