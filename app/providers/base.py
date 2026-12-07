from app.schemas import ChatCompletionRequest,ChatCompletionResponse
from abc import ABC, abstractmethod

class Provider(ABC):
    """Contract every provider adapter must follow."""
    name:str #groq,gemini...any from model.toml
    @classmethod
    @abstractmethod
    async def chat_completion(request:ChatCompletionRequest, upstream_model:str)->ChatCompletionResponse:
        ...
