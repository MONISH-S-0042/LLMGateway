import json
from collections.abc import AsyncIterator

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

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}"}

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
                headers=self._headers(),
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

    async def chat_completion_stream(
        self, request: ChatCompletionRequest, upstream_model: str
    ) -> AsyncIterator[dict]:
        payload = request.model_dump(exclude_unset=True)
        payload["model"] = upstream_model
        payload["stream"] = True
        payload.setdefault("stream_options", {"include_usage": True})

        try:
            async with self._client.stream(
                "POST",
                f"{self._base_url}/chat/completions",
                json=payload,
                headers=self._headers(),
            ) as response:
                if response.status_code != 200:
                    await response.aread()
                    raise _to_gateway_error(response)

                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError as exc:
                        raise ProviderError(
                            "Groq sent an invalid stream chunk"
                        ) from exc
                    chunk["model"] = request.model
                    yield chunk
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError("Groq did not respond in time") from exc
        except httpx.HTTPError as exc:
            raise ProviderError("Lost connection to Groq") from exc
