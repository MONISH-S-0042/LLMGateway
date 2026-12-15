import logging

from fastapi import FastAPI
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

logger = logging.getLogger("gateway")

SECONDS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120)

REQUESTS = Counter(
    "gateway_requests_total",
    "Requests handled, by model, outcome and cache result",
    ["model", "outcome", "cache"],
)
DURATION = Histogram(
    "gateway_request_duration_seconds",
    "Time to finish a request",
    ["model", "stream", "status"],
    buckets=SECONDS,
)
FIRST_CHUNK = Histogram(
    "gateway_time_to_first_chunk_seconds",
    "Time until the first chunk of a streamed answer",
    ["model"],
    buckets=SECONDS,
)
TOKENS = Counter("gateway_tokens_total", "Tokens used", ["model", "kind"])
CACHED_TOKENS = Counter(
    "gateway_cached_prompt_tokens_total",
    "Prompt tokens the provider served from its cache",
    ["model"],
)
COST = Counter("gateway_cost_micro_usd_total", "Money spent, in micro-dollars", ["model"])
SAVED = Counter(
    "gateway_saved_micro_usd_total", "Money saved by the gateway cache, in micro-dollars", ["model"]
)
FALLBACKS = Counter(
    "gateway_fallbacks_total", "Requests answered by a fallback model", ["from_model", "to_model"]
)
PROVIDER_FAILURES = Counter(
    "gateway_provider_failures_total", "Model calls that failed after all retries", ["model"]
)
CIRCUIT_OPENED = Counter(
    "gateway_circuit_opened_total", "Times a model's circuit was opened", ["model"]
)
CIRCUIT_STATE = Gauge("gateway_circuit_state", "0 = closed, 1 = open, 2 = probing", ["model"])
INFLIGHT = Gauge("gateway_inflight_slots", "Cacheable requests running right now")
BACKGROUND = Gauge("gateway_background_tasks", "Usage and cache writes still pending")
USAGE_QUEUE = Gauge("gateway_usage_queue_size", "Usage records waiting to be written")
USAGE_LOST = Counter("gateway_usage_records_lost_total", "Usage records that could not be written")


def observe_request(catalog: dict, record) -> None:
    # called once per request, from record_usage. It must never break a request.
    try:
        # a label must come from a small fixed set: never use text the client sent
        model = record.model if record.model in catalog else "unknown"
        outcome = (record.error_code or "error") if record.status == "error" else record.status
        REQUESTS.labels(model, outcome, record.cache_status or "none").inc()

        if record.latency_ms is not None:
            stream = str(bool(record.stream)).lower()
            DURATION.labels(model, stream, record.status).observe(record.latency_ms / 1000)
        if record.time_to_first_chunk_ms is not None:
            FIRST_CHUNK.labels(model).observe(record.time_to_first_chunk_ms / 1000)

        prompt = record.prompt_tokens or 0
        completion = record.completion_tokens or 0
        if record.total_tokens is not None:
            completion = max(completion, record.total_tokens - prompt)  # thinking tokens
        if prompt:
            TOKENS.labels(model, "prompt").inc(prompt)
        if completion:
            TOKENS.labels(model, "completion").inc(completion)
        if record.cached_prompt_tokens:
            CACHED_TOKENS.labels(model).inc(record.cached_prompt_tokens)
        if record.cost_micro_usd:
            COST.labels(model).inc(record.cost_micro_usd)
        if record.saved_micro_usd:
            SAVED.labels(model).inc(record.saved_micro_usd)
    except Exception:
        logger.exception("Could not update metrics")


async def refresh_gauges(app: FastAPI) -> None:
    # gauges that are read when Prometheus asks, not updated as things happen
    INFLIGHT.set(len(app.state.inflight))
    BACKGROUND.set(len(app.state.background_tasks))
    USAGE_QUEUE.set(app.state.usage_writer.pending)
    for model_id in app.state.catalog:
        state = await app.state.breaker.state(model_id)
        if state is not None:  # None means Redis could not be read: keep the old value
            CIRCUIT_STATE.labels(model_id).set(state)


def render() -> tuple[bytes, str]:
    return generate_latest(), CONTENT_TYPE_LATEST
