import json
import time
from collections.abc import AsyncIterator
from contextlib import aclosing

from fastapi import APIRouter, Request, Response
from fastapi.responses import StreamingResponse

from app.auth import Caller, CallerDep
from app.cache import (
    StreamRecorder,
    age_seconds,
    cache_key,
    decide,
    get_entry,
    response_entry,
    store_later,
)
from app.config import ModelEntry, get_settings
from app.costs import cost_micro_usd
from app.errors import GatewayError
from app.limits import QuotaInfo, check_budget, check_request_limit, check_token_quota
from app.resilience import call_with_retries, open_stream_with_retries, with_fallbacks
from app.routing import resolve_model
from app.schemas import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    ErrorBody,
    ErrorResponse,
    Usage,
)
from app.usage import UsageRecord, record_usage

router = APIRouter()


def _sse(payload: dict) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode()


def _error_event(exc: GatewayError) -> bytes:
    body = ErrorResponse(
        error=ErrorBody(message=exc.message, type=exc.error_type, param=exc.param, code=exc.code)
    )
    return _sse(body.model_dump())


def _retry_settings() -> dict:
    s = get_settings()
    return {
        "max_attempts": s.retry_max_attempts,
        "base_delay": s.retry_base_delay_seconds,
        "max_delay": s.retry_max_delay_seconds,
    }


def _candidates(request: Request, caller: Caller, entry: ModelEntry) -> list[ModelEntry]:
    catalog = request.app.state.catalog
    providers = request.app.state.providers
    chain = [entry]
    for model_id in entry.fallbacks:
        fallback = catalog.get(model_id)
        if (
            fallback is not None
            and fallback.provider in providers
            and caller.allows(fallback.id)
            and fallback not in chain
        ):
            chain.append(fallback)
    return chain


def _fallback_headers(requested: ModelEntry, served: ModelEntry) -> dict[str, str]:
    if served.id == requested.id:
        return {}
    return {
        "X-Gateway-Served-Model": served.id,
        "X-Gateway-Fallback-From": requested.id,
    }


def _cache_headers(cache_status: str | None, cached: dict | None = None) -> dict[str, str]:
    if cache_status is None:
        return {}
    headers = {"X-Gateway-Cache": cache_status}
    if cache_status == "hit" and cached is not None:
        headers["Age"] = str(age_seconds(cached))
    return headers


def _cached_response(
    cached: dict | None, stream: bool
) -> ChatCompletionResponse | list[dict] | None:
    # turns a stored entry into something we can serve, or None if it is unusable
    if cached is None or cached.get("stream") != stream:
        return None
    if stream:
        chunks = cached.get("chunks")
        return chunks if isinstance(chunks, list) and chunks else None
    try:
        return ChatCompletionResponse.model_validate(cached.get("body"))
    except ValueError:
        return None


def _log(
    request: Request,
    caller: Caller,
    body: ChatCompletionRequest,
    entry: ModelEntry | None,
    started: float,
    *,
    status: str,
    http_status: int,
    error_code: str | None = None,
    usage: Usage | None = None,
    time_to_first_chunk_ms: int | None = None,
    cache_status: str | None = None,
    saved_micro_usd: int = 0,
) -> int:
    prompt = usage.prompt_tokens if usage else None
    completion = usage.completion_tokens if usage else None
    total = usage.total_tokens if usage else None
    cost = cost_micro_usd(entry, prompt, completion, total) if entry and usage else 0
    record_usage(
        request.app,
        UsageRecord(
            key_id=caller.key_id,
            team_id=caller.team_id,
            request_id=request.state.request_id,
            model=entry.id if entry else body.model,
            requested_model=body.model,
            stream=body.stream,
            status=status,
            http_status=http_status,
            provider=entry.provider if entry else None,
            upstream_model=entry.upstream_model if entry else None,
            error_code=error_code,
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=total,
            cost_micro_usd=cost,
            latency_ms=int((time.perf_counter() - started) * 1000),
            time_to_first_chunk_ms=time_to_first_chunk_ms,
            cache_status=cache_status,
            saved_micro_usd=saved_micro_usd,
        ),
        caller.token_window_minutes,
    )
    return cost


class _StreamTracker:
    def __init__(
        self,
        request: Request,
        caller: Caller,
        body: ChatCompletionRequest,
        entry: ModelEntry,
        started: float,
        cache_status: str | None = None,
    ):
        self.request = request
        self.caller = caller
        self.body = body
        self.entry = entry
        self.started = started
        self.cache_status = cache_status
        self.first_chunk_ms: int | None = None
        self.usage: Usage | None = None
        self.status = "client_disconnected"
        self.error_code: str | None = None
        self.recorder: StreamRecorder | None = None
        self.cache_key: str | None = None

    def on_chunk(self, chunk: dict) -> None:
        if self.first_chunk_ms is None:
            self.first_chunk_ms = int((time.perf_counter() - self.started) * 1000)
        raw_usage = chunk.get("usage")
        if isinstance(raw_usage, dict) and raw_usage:
            self.usage = Usage.model_validate(raw_usage)
        if self.recorder is not None:
            self.recorder.add(chunk)

    def finish(self) -> None:
        cost = _log(
            self.request,
            self.caller,
            self.body,
            self.entry,
            self.started,
            status=self.status,
            http_status=200,
            error_code=self.error_code,
            usage=self.usage,
            time_to_first_chunk_ms=self.first_chunk_ms,
            cache_status=self.cache_status,
        )
        if self.recorder is not None and self.cache_key is not None and self.status == "success":
            stored = self.recorder.entry(
                model=self.entry.id,
                provider=self.entry.provider,
                upstream_model=self.entry.upstream_model,
                cost_micro_usd=cost,
            )
            if stored is not None:
                s = get_settings()
                store_later(
                    self.request.app,
                    self.cache_key,
                    stored,
                    s.cache_ttl_seconds,
                    s.cache_max_entry_bytes,
                )
        self.recorder = None  # let go of the collected chunks


async def _event_stream(
    first: dict, stream: AsyncIterator[dict], tracker: _StreamTracker
) -> AsyncIterator[bytes]:
    try:
        async with aclosing(stream):
            yield _sse(first)
            async for chunk in stream:
                tracker.on_chunk(chunk)
                yield _sse(chunk)
        tracker.status = "success"
    except GatewayError as exc:
        tracker.status = "error"
        tracker.error_code = exc.code
        yield _error_event(exc)
    finally:
        tracker.finish()
    yield b"data: [DONE]\n\n"


async def _replay_stream(
    request: Request,
    caller: Caller,
    body: ChatCompletionRequest,
    entry: ModelEntry,
    started: float,
    chunks: list[dict],
    saved_micro_usd: int,
) -> AsyncIterator[bytes]:
    status = "client_disconnected"
    first_chunk_ms: int | None = None
    try:
        for chunk in chunks:
            if first_chunk_ms is None:
                first_chunk_ms = int((time.perf_counter() - started) * 1000)
            yield _sse(chunk)
        status = "success"
    finally:
        _log(
            request,
            caller,
            body,
            entry,
            started,
            status=status,
            http_status=200,
            time_to_first_chunk_ms=first_chunk_ms,
            cache_status="hit",
            saved_micro_usd=saved_micro_usd if status == "success" else 0,
        )
    yield b"data: [DONE]\n\n"


@router.post("/v1/chat/completions", response_model=ChatCompletionResponse)
async def chat_completions(
    body: ChatCompletionRequest,
    request: Request,
    response: Response,
    caller: CallerDep,
) -> ChatCompletionResponse | StreamingResponse:
    started = time.perf_counter()
    entry: ModelEntry | None = None
    cache_status: str | None = None
    try:
        redis = request.app.state.redis
        providers = request.app.state.providers
        settings = get_settings()
        rate_info = await check_request_limit(redis, caller)

        entry = resolve_model(
            body,
            request.app.state.catalog,
            request.app.state.aliases,
            providers,
            caller,
        )

        quota_info = await check_token_quota(redis, caller)
        await check_budget(redis, request.app.state.session_factory, caller)

        rate_headers = {
            **(rate_info.headers() if rate_info else {}),
            **(quota_info.headers() if quota_info else {}),
        }

        key: str | None = None
        cache_mode = decide(caller.cache_enabled, body, request.headers.get("x-gateway-cache"))
        if cache_mode == "bypass":
            cache_status = "bypass"
        elif cache_mode == "use":
            key = cache_key(caller.team_id, entry.id, body)
            cached = await get_entry(redis, key)
            hit = _cached_response(cached, body.stream)
            if hit is not None and cached is not None:
                hit_headers = {**rate_headers, **_cache_headers("hit", cached)}
                saved = int(cached.get("cost_micro_usd") or 0)
                if isinstance(hit, ChatCompletionResponse):
                    response.headers.update(hit_headers)
                    _log(
                        request,
                        caller,
                        body,
                        entry,
                        started,
                        status="success",
                        http_status=200,
                        cache_status="hit",
                        saved_micro_usd=saved,
                    )
                    return hit
                return StreamingResponse(
                    _replay_stream(request, caller, body, entry, started, hit, saved),
                    media_type="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "X-Accel-Buffering": "no",
                        **hit_headers,
                    },
                )
            cache_status = "miss"

        candidates = _candidates(request, caller, entry)

        if not body.stream:

            async def attempt(candidate: ModelEntry) -> ChatCompletionResponse:
                attempt_body = body.model_copy(update={"model": candidate.id})
                return await call_with_retries(
                    lambda: providers[candidate.provider].chat_completion(
                        attempt_body,
                        candidate.upstream_model,
                        candidate.timeout_seconds,
                    ),
                    label=candidate.id,
                    **_retry_settings(),
                )

            served, result = await with_fallbacks(candidates, attempt, request.app.state.breaker)
            headers = {
                **rate_headers,
                **_fallback_headers(entry, served),
                **_cache_headers(cache_status),
            }
            used = (result.usage.total_tokens or 0) if result.usage else 0
            if quota_info:
                headers.update(
                    QuotaInfo(quota_info.limit, max(0, quota_info.remaining - used)).headers()
                )
            response.headers.update(headers)
            cost = _log(
                request,
                caller,
                body,
                served,
                started,
                status="success",
                http_status=200,
                usage=result.usage,
                cache_status=cache_status,
            )
            if key is not None and served.id == entry.id:
                stored = response_entry(
                    result.model_dump(mode="json"),
                    model=served.id,
                    provider=served.provider,
                    upstream_model=served.upstream_model,
                    cost_micro_usd=cost,
                )
                if stored is not None:
                    store_later(
                        request.app,
                        key,
                        stored,
                        settings.cache_ttl_seconds,
                        settings.cache_max_entry_bytes,
                    )
            return result

        async def open_stream(candidate: ModelEntry):
            attempt_body = body.model_copy(update={"model": candidate.id})
            return await open_stream_with_retries(
                lambda: providers[candidate.provider].chat_completion_stream(
                    attempt_body, candidate.upstream_model, candidate.timeout_seconds
                ),
                label=candidate.id,
                **_retry_settings(),
            )

        served, (stream, first) = await with_fallbacks(
            candidates, open_stream, request.app.state.breaker
        )
        tracker = _StreamTracker(request, caller, body, served, started, cache_status)
        if key is not None and served.id == entry.id:
            tracker.recorder = StreamRecorder(settings.cache_max_entry_bytes)
            tracker.cache_key = key
        tracker.on_chunk(first)
        return StreamingResponse(
            _event_stream(first, stream, tracker),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                **rate_headers,
                **_fallback_headers(entry, served),
                **_cache_headers(cache_status),
            },
        )
    except GatewayError as exc:
        _log(
            request,
            caller,
            body,
            entry,
            started,
            status="error",
            http_status=exc.status_code,
            error_code=exc.code,
            cache_status=cache_status,
        )
        raise
    except Exception:
        _log(
            request,
            caller,
            body,
            entry,
            started,
            status="error",
            http_status=500,
            error_code="internal_error",
            cache_status=cache_status,
        )
        raise
