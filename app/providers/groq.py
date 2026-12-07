import httpx

from app.errors import (
    GatewayError,
    InvalidRequestError,
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)
from app.providers.base import Provider
from app.schemas import ChatCompletionRequest, ChatCompletionResponse


def _extract_message(response: httpx.Response) -> str:
    try:
        return str(response.json()["error"]["message"])
    except (ValueError, KeyError, TypeError):
        return response.text[:200]


def _to_gateway_error(response: httpx.Response) -> GatewayError:
    status = response.status_code
    if status == 429:
        return ProviderRateLimitError(f"Groq rate limit: {_extract_message(response)}")
    if status in (400, 422):
        return InvalidRequestError(_extract_message(response))
    return ProviderError(f"Groq error {status}")


class GroqProvider(Provider):
    name = "groq"

    def __init__(self, client: httpx.AsyncClient, api_key: str, base_url: str):
        self._client = client
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")

    async def chat_completion(
        self, request: ChatCompletionRequest, upstream_model: str
    ) -> ChatCompletionResponse:
        payload = request.model_dump(exclude_unset=True)
        payload["model"] = upstream_model
        payload["stream"] = False

        try:
            response = await self._client.post(
                f"{self._base_url}/chat/completions",
                json=payload,
                headers={"Authorization": f"Bearer {self._api_key}"},
            )
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError("Groq did not respond in time") from exc
        except httpx.HTTPError as exc:
            raise ProviderError("Could not reach Groq") from exc

        if response.status_code != 200:
            raise _to_gateway_error(response)

        try:
            data = response.json()
            data["model"] = request.model
            return ChatCompletionResponse(**data)
        except (ValueError, TypeError) as exc:
            raise ProviderError("Groq returned an invalid response") from exc
