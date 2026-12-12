import json
import time
from collections.abc import AsyncIterator
from contextlib import aclosing

from fastapi import APIRouter, Request, Response
from fastapi.responses import StreamingResponse

from app.auth import Caller, CallerDep
from app.config import ModelEntry
from app.costs import cost_micro_usd
from app.errors import GatewayError, ModelNotFoundError, ProviderError
from app.limits import QuotaInfo, check_budget, check_request_limit, check_token_quota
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
        error=ErrorBody(
            message=exc.message, type=exc.error_type, param=exc.param, code=exc.code
        )
    )
    return _sse(body.model_dump())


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
) -> None:
    prompt = usage.prompt_tokens if usage else None
    completion = usage.completion_tokens if usage else None
    total = usage.total_tokens if usage else None
    cost = cost_micro_usd(entry, prompt, completion) if entry and usage else 0
    record_usage(
        request.app,
        UsageRecord(
            key_id=caller.key_id,
            team_id=caller.team_id,
            request_id=request.state.request_id,
            model=body.model,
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
        ),
        caller.token_window_minutes,
    )


class _StreamTracker:
    def __init__(
        self,
        request: Request,
        caller: Caller,
        body: ChatCompletionRequest,
        entry: ModelEntry,
        started: float,
    ):
        self.request = request
        self.caller = caller
        self.body = body
        self.entry = entry
        self.started = started
        self.first_chunk_ms: int | None = None
        self.usage: Usage | None = None
        self.status = "client_disconnected"
        self.error_code: str | None = None

    def on_chunk(self, chunk: dict) -> None:
        if self.first_chunk_ms is None:
            self.first_chunk_ms = int((time.perf_counter() - self.started) * 1000)
        raw_usage = chunk.get("usage")
        if isinstance(raw_usage, dict) and raw_usage:
            self.usage = Usage.model_validate(raw_usage)

    def finish(self) -> None:
        _log(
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
        )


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


@router.post("/v1/chat/completions", response_model=ChatCompletionResponse)
async def chat_completions(
    body: ChatCompletionRequest,
    request: Request,
    response: Response,
    caller: CallerDep,
) -> ChatCompletionResponse | StreamingResponse:
    started = time.perf_counter()
    entry: ModelEntry | None = None
    try:
        redis = request.app.state.redis
        rate_info = await check_request_limit(redis, caller)

        entry = request.app.state.catalog.get(body.model)
        if entry is None:
            raise ModelNotFoundError(f"Model '{body.model}' not found", param="model")
        caller.check_model(body.model)

        provider = request.app.state.providers.get(entry.provider)
        if provider is None:
            raise ModelNotFoundError(
                f"Model '{body.model}' is not available", param="model"
            )

        quota_info = await check_token_quota(redis, caller)
        await check_budget(redis, request.app.state.session_factory, caller)

        rate_headers = {
            **(rate_info.headers() if rate_info else {}),
            **(quota_info.headers() if quota_info else {}),
        }

        if not body.stream:
            result = await provider.chat_completion(body, entry.upstream_model)
            used = (result.usage.total_tokens or 0) if result.usage else 0
            if quota_info:
                rate_headers.update(
                    QuotaInfo(
                        quota_info.limit, max(0, quota_info.remaining - used)
                    ).headers()
                )
            response.headers.update(rate_headers)
            _log(
                request,
                caller,
                body,
                entry,
                started,
                status="success",
                http_status=200,
                usage=result.usage,
            )
            return result

        stream = provider.chat_completion_stream(body, entry.upstream_model)
        try:
            first = await anext(stream)
        except StopAsyncIteration:
            raise ProviderError("Provider returned an empty stream") from None

        tracker = _StreamTracker(request, caller, body, entry, started)
        tracker.on_chunk(first)
        return StreamingResponse(
            _event_stream(first, stream, tracker),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                **rate_headers,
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
        )
        raise
