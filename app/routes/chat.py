import json
from collections.abc import AsyncIterator
from contextlib import aclosing

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from app.auth import CallerDep
from app.errors import GatewayError, ModelNotFoundError, ProviderError
from app.schemas import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    ErrorBody,
    ErrorResponse,
)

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


async def _event_stream(
    first: dict, stream: AsyncIterator[dict]
) -> AsyncIterator[bytes]:
    try:
        async with aclosing(stream):
            yield _sse(first)
            async for chunk in stream:
                yield _sse(chunk)
    except GatewayError as exc:
        yield _error_event(exc)
    yield b"data: [DONE]\n\n"


@router.post("/v1/chat/completions", response_model=ChatCompletionResponse)
async def chat_completions(
    body: ChatCompletionRequest, request: Request, caller: CallerDep
) -> ChatCompletionResponse | StreamingResponse:
    entry = request.app.state.catalog.get(body.model)
    if entry is None:
        raise ModelNotFoundError(f"Model '{body.model}' not found", param="model")
    caller.check_model(body.model)
    provider = request.app.state.providers.get(entry.provider)
    if provider is None:
        raise ModelNotFoundError(
            f"Model '{body.model}' is not available", param="model"
        )

    if not body.stream:
        return await provider.chat_completion(body, entry.upstream_model)

    stream = provider.chat_completion_stream(body, entry.upstream_model)
    try:
        first = await anext(stream)
    except StopAsyncIteration:
        raise ProviderError("Provider returned an empty stream") from None

    return StreamingResponse(
        _event_stream(first, stream),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
