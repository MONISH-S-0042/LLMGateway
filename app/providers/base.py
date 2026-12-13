from abc import ABC, abstractmethod
from collections.abc import AsyncIterator

from app.schemas import ChatCompletionRequest, ChatCompletionResponse


class Provider(ABC):
    """Contract every provider adapter must follow."""

    name: str

    @abstractmethod
    async def chat_completion(
        self,
        request: ChatCompletionRequest,
        upstream_model: str,
        timeout: float | None = None,
    ) -> ChatCompletionResponse:
        """Return one complete OpenAI-shaped response."""
        ...

    @abstractmethod
    def chat_completion_stream(
        self,
        request: ChatCompletionRequest,
        upstream_model: str,
        timeout: float | None = None,
    ) -> AsyncIterator[dict]:
        """Yield OpenAI-shaped chunks (as dicts) one at a time.

        Every chunk's "model" is set to request.model. Failures that happen
        before the first chunk must raise a GatewayError before anything is yielded.
        """
        ...
