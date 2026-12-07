from abc import ABC, abstractmethod

from app.schemas import ChatCompletionRequest, ChatCompletionResponse


class Provider(ABC):
    """Contract every provider adapter must follow."""

    name: str  # groq,gemini...any from model.toml

    @abstractmethod
    async def chat_completion(
        self,request: ChatCompletionRequest, upstream_model: str
    ) -> ChatCompletionResponse: ...
