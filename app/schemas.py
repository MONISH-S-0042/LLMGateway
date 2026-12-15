from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _OpenModel(BaseModel):
    """Base class: keep unknown fields instead of rejecting them."""

    model_config = ConfigDict(extra="allow")


# --- Chat request ---


class ChatMessage(_OpenModel):
    role: Literal["system", "user", "assistant", "tool", "developer"]
    content: str | list[dict] | None = None


class ChatCompletionRequest(_OpenModel):
    model: str
    messages: list[ChatMessage] = Field(min_length=1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, ge=0, le=1)
    max_tokens: int | None = Field(default=None, gt=0)
    max_completion_tokens: int | None = Field(default=None, gt=0)
    n: int | None = Field(default=None, ge=1)
    stop: str | list[str] | None = None
    seed: int | None = None
    stream: bool = False


# --- Chat response ---


class Usage(_OpenModel):
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None

    @property
    def cached_tokens(self) -> int:
        # how many prompt tokens the provider says it served from its own prompt cache
        details = (self.model_extra or {}).get("prompt_tokens_details")
        if not isinstance(details, dict):
            return 0
        cached = details.get("cached_tokens")
        if not isinstance(cached, int) or isinstance(cached, bool):
            return 0
        return max(0, min(cached, self.prompt_tokens or 0))


class ResponseMessage(_OpenModel):
    role: str = "assistant"
    content: str | None = None


class Choice(_OpenModel):
    index: int
    message: ResponseMessage
    finish_reason: str | None = None


class ChatCompletionResponse(_OpenModel):
    id: str
    object: Literal["chat.completion"] = "chat.completion"
    created: int
    model: str
    choices: list[Choice]
    usage: Usage | None = None


# --- Errors ---


class ErrorBody(BaseModel):
    message: str
    type: str
    param: str | None = None
    code: str | None = None


class ErrorResponse(BaseModel):
    error: ErrorBody


# --- Models list ---


class ModelObject(BaseModel):
    id: str
    object: Literal["model"] = "model"
    created: int = 0
    owned_by: str


class ModelList(BaseModel):
    object: Literal["list"] = "list"
    data: list[ModelObject]
