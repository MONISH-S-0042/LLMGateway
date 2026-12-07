from fastapi import APIRouter, Request

from app.errors import InvalidRequestError, ModelNotFoundError
from app.schemas import ChatCompletionRequest, ChatCompletionResponse

router = APIRouter()


@router.post("/v1/chat/completions")
async def chat_completions(
    body: ChatCompletionRequest, request: Request
) -> ChatCompletionResponse:
    if body.stream:
        raise InvalidRequestError("Streaming is not supported yet", param="stream")

    entry = request.app.state.catalog.get(body.model)
    if entry is None:
        raise ModelNotFoundError(f"Model '{body.model}' not found", param="model")

    provider = request.app.state.providers.get(entry.provider)
    if provider is None:
        raise ModelNotFoundError(
            f"Model '{body.model}' is not available", param="model"
        )

    return await provider.chat_completion(body, entry.upstream_model)
