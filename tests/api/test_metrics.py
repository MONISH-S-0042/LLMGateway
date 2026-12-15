# tests/api/test_metrics.py

from prometheus_client import REGISTRY

from tests.api.helpers import ADMIN
from tests.api.support import ScriptedProvider, new_cache_key, send, usage_with


def value(name: str, **labels) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


class Delta:
    # the metrics live as long as the test process does, so tests compare before and after
    def __init__(self, name: str, **labels):
        self.name = name
        self.labels = labels
        self.before = value(name, **labels)

    def __call__(self) -> float:
        return value(self.name, **self.labels) - self.before


async def test_metrics_need_the_admin_key(gw):
    assert (await gw.client.get("/metrics")).status_code == 401
    response = await gw.client.get("/metrics", headers=ADMIN)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "# TYPE gateway_requests_total counter" in response.text


async def test_a_request_is_counted_timed_and_priced(gw):
    requests = Delta("gateway_requests_total", model="groq/fast", outcome="success", cache="none")
    prompt = Delta("gateway_tokens_total", model="groq/fast", kind="prompt")
    completion = Delta("gateway_tokens_total", model="groq/fast", kind="completion")
    cost = Delta("gateway_cost_micro_usd_total", model="groq/fast")
    timed = Delta(
        "gateway_request_duration_seconds_count",
        model="groq/fast",
        stream="false",
        status="success",
    )
    key = (await gw.create_key())["key"]
    await gw.chat(key)
    assert (requests(), prompt(), completion(), cost(), timed()) == (1, 2, 20, 42, 1)


async def test_unknown_models_share_one_label(gw):
    unknown = Delta(
        "gateway_requests_total", model="unknown", outcome="model_not_found", cache="none"
    )
    key = (await gw.create_key())["key"]
    for name in ("banana", "mango"):
        assert (await gw.chat(key, model=name)).status_code == 404
    assert unknown() == 2
    seen = {s.labels.get("model") for family in REGISTRY.collect() for s in family.samples}
    assert "banana" not in seen
    assert "mango" not in seen


async def test_cache_hits_are_counted_with_their_savings(gw):
    misses = Delta("gateway_requests_total", model="groq/fast", outcome="success", cache="miss")
    hits = Delta("gateway_requests_total", model="groq/fast", outcome="success", cache="hit")
    saved = Delta("gateway_saved_micro_usd_total", model="groq/fast")
    cost = Delta("gateway_cost_micro_usd_total", model="groq/fast")
    key = (await new_cache_key(gw))["key"]
    await send(gw, key)
    await send(gw, key)
    assert (misses(), hits(), saved(), cost()) == (1, 1, 42, 42)


async def test_fallbacks_and_provider_failures_are_counted(gw):
    fallbacks = Delta("gateway_fallbacks_total", from_model="groq/fast", to_model="groq/smart")
    failures = Delta("gateway_provider_failures_total", model="groq/fast")
    gw.set_fake(fail_models={"fast-up": 503})
    key = (await gw.create_key())["key"]
    response = await gw.chat(key)
    assert response.headers["x-gateway-served-model"] == "groq/smart"
    assert (fallbacks(), failures()) == (1, 1)


async def test_the_circuit_is_counted_and_shown_as_a_gauge(gw):
    opened = Delta("gateway_circuit_opened_total", model="gemini/lite")
    key = (await gw.create_key())["key"]
    gw.set_fake(fail_models={"lite-up": 503})
    for _ in range(5):
        assert (await gw.chat(key, model="gemini/lite")).status_code == 502
    assert opened() == 1
    assert (await gw.client.get("/metrics", headers=ADMIN)).status_code == 200
    assert value("gateway_circuit_state", model="gemini/lite") == 1
    assert value("gateway_circuit_state", model="groq/fast") == 0


async def test_streams_have_a_time_to_first_chunk(gw):
    first_chunk = Delta("gateway_time_to_first_chunk_seconds_count", model="groq/fast")
    timed = Delta(
        "gateway_request_duration_seconds_count",
        model="groq/fast",
        stream="true",
        status="success",
    )
    key = (await gw.create_key())["key"]
    await gw.chat(key, stream=True)
    assert (first_chunk(), timed()) == (1, 1)


async def test_provider_cached_tokens_are_counted(gw):
    cached = Delta("gateway_cached_prompt_tokens_total", model="groq/fast")
    scripted = ScriptedProvider(usage=usage_with({"cached_tokens": 800}))
    gw.app.state.providers = {**gw.app.state.providers, "groq": scripted}
    key = (await gw.create_key())["key"]
    await gw.chat(key)
    assert cached() == 800


async def test_work_in_progress_gauges_return_to_zero(gw):
    key = (await gw.create_key())["key"]
    await gw.chat_settled(key)
    assert (await gw.client.get("/metrics", headers=ADMIN)).status_code == 200
    assert value("gateway_inflight_slots") == 0
    assert value("gateway_background_tasks") == 0


async def test_late_failures_do_not_count_as_new_openings(gw):
    opened = Delta("gateway_circuit_opened_total", model="gemini/lite")
    breaker = gw.app.state.breaker
    for _ in range(5):
        await breaker.record_failure("gemini/lite")
    for _ in range(4):  # requests that were already running when the circuit opened
        await breaker.record_failure("gemini/lite")
    assert opened() == 1
    await gw.redis.delete("cb:gemini/lite:open")  # the cool-down is over and the probe fails
    await breaker.record_failure("gemini/lite")
    assert opened() == 2
