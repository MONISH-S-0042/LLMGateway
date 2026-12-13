import json
import logging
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

logger = logging.getLogger("gateway")


def _extract_message(response: httpx.Response) -> str:
    try:
        return str(response.json()["error"]["message"])
    except (ValueError, KeyError, TypeError):
        return response.text[:200]


def _timeout_arg(timeout: float | None):
    return httpx.USE_CLIENT_DEFAULT if timeout is None else timeout


class OpenAICompatibleProvider(Provider):
    label = "Provider"
    send_stream_usage = True

    def __init__(self, client: httpx.AsyncClient, api_key: str, base_url: str):
        self._client = client
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}"}

    def _to_gateway_error(self, response: httpx.Response) -> GatewayError:
        logger.warning(
            "%s returned HTTP %s: %s",
            self.label,
            response.status_code,
            _extract_message(response),
        )
        status = response.status_code
        if status == 429:
            return ProviderRateLimitError(
                f"{self.label} rate limit: {_extract_message(response)}"
            )
        if status in (400, 422):
            return InvalidRequestError(_extract_message(response))
        if status in (500, 502, 503, 504):
            return ProviderError(f"{self.label} error {status}", retryable=True)
        return ProviderError(f"{self.label} error {status}")

    async def chat_completion(
        self,
        request: ChatCompletionRequest,
        upstream_model: str,
        timeout: float | None = None,
    ) -> ChatCompletionResponse:
        payload = request.model_dump(exclude_unset=True)
        payload["model"] = upstream_model
        payload["stream"] = False

        try:
            response = await self._client.post(
                f"{self._base_url}/chat/completions",
                json=payload,
                headers=self._headers(),
                timeout=_timeout_arg(timeout),
            )
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(f"{self.label} did not respond in time") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"Could not reach {self.label}", retryable=True
            ) from exc

        if response.status_code != 200:
            raise self._to_gateway_error(response)

        try:
            data = response.json()
            data["model"] = request.model
            return ChatCompletionResponse(**data)
        except (ValueError, TypeError) as exc:
            raise ProviderError(f"{self.label} returned an invalid response") from exc

    async def chat_completion_stream(
        self,
        request: ChatCompletionRequest,
        upstream_model: str,
        timeout: float | None = None,
    ) -> AsyncIterator[dict]:
        payload = request.model_dump(exclude_unset=True)
        payload["model"] = upstream_model
        payload["stream"] = True
        if self.send_stream_usage:
            payload.setdefault("stream_options", {"include_usage": True})

        try:
            async with self._client.stream(
                "POST",
                f"{self._base_url}/chat/completions",
                json=payload,
                headers=self._headers(),
                timeout=_timeout_arg(timeout),
            ) as response:
                if response.status_code != 200:
                    await response.aread()
                    raise self._to_gateway_error(response)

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
                            f"{self.label} sent an invalid stream chunk"
                        ) from exc
                    chunk["model"] = request.model
                    yield chunk
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(f"{self.label} did not respond in time") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"Lost connection to {self.label}", retryable=True
            ) from exc
