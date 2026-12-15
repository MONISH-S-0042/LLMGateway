# tests/api/support.py

import asyncio
from datetime import UTC, datetime

from app.providers.base import Provider
from app.schemas import ChatCompletionResponse

USAGE_SMALL = {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}

# The fake provider counts one prompt token per 4 characters (rounded down) and answers with
# 20 words. A prompt of 8 or 9 characters is therefore exactly 2 prompt tokens, which costs
# 2 x 1.0 + 20 x 2.0 = 42 micro-dollars on groq/fast in the test catalog.


def body(content: str = "2 plus 2", **extra) -> dict:
    # a request that can be cached: temperature is exactly 0
    return {
        "model": "groq/fast",
        "temperature": 0,
        "messages": [{"role": "user", "content": content}],
    } | extra


def plain(content: str = "Say hello", **extra) -> dict:
    return {"model": "groq/fast", "messages": [{"role": "user", "content": content}]} | extra


def usage_with(details, prompt: int = 1000) -> dict:
    usage = {"prompt_tokens": prompt, "completion_tokens": 10, "total_tokens": prompt + 10}
    if details is not None:
        usage["prompt_tokens_details"] = details
    return usage


async def send(gw, key: str, request_body: dict | None = None, headers: dict | None = None):
    # one request, then wait until its background writes are finished
    response = await gw.post_chat(key, body() if request_body is None else request_body, headers)
    await gw.drain()
    return response


async def warm_up(gw, count: int = 5) -> None:
    # open the database and Redis connections now, so a burst is not spread out by connection setup
    await asyncio.gather(*[gw.client.get("/ready") for _ in range(count)])


async def new_cache_key(gw, **fields) -> dict:
    return await gw.create_key(cache_enabled=True, **fields)


async def spent_micro(gw, key_id: int) -> int:
    month = datetime.now(UTC).strftime("%Y-%m")
    return int(await gw.redis.get(f"budget:{key_id}:{month}") or 0)


async def used_tokens(gw, key_id: int) -> int:
    keys = await gw.redis_keys(f"rl:{key_id}:tok:*")
    return sum([int(await gw.redis.get(key)) for key in keys])


def completion(model: str, finish: str = "stop", usage: dict | None = None):
    return ChatCompletionResponse(
        id="stub-1",
        created=1,
        model=model,
        choices=[
            {
                "index": 0,
                "message": {"role": "assistant", "content": "stub answer"},
                "finish_reason": finish,
            }
        ],
        usage=usage or USAGE_SMALL,
    )


def stream_chunks(model: str, finish: str = "stop", usage: dict | None = None) -> list[dict]:
    base = {"id": "stub-s", "object": "chat.completion.chunk", "model": model}
    chunks = [
        base | {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hi"}}]},
        base | {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
    ]
    if usage is not None:
        chunks.append(base | {"choices": [], "usage": usage})
    return chunks


class ScriptedProvider(Provider):
    # answers every call with a fixed result, whatever it is asked
    name = "groq"

    def __init__(self, *, finish: str = "stop", usage: dict | None = None, stream_usage=True):
        self.finish = finish
        self.usage = usage or USAGE_SMALL
        self.stream_usage = stream_usage

    async def chat_completion(self, request, upstream_model, timeout=None):
        return completion(request.model, self.finish, self.usage)

    async def chat_completion_stream(self, request, upstream_model, timeout=None):
        usage = self.usage if self.stream_usage else None
        for chunk in stream_chunks(request.model, self.finish, usage):
            yield chunk


class Crashes(Provider):
    # fails with an unexpected error, not one of the gateway's own
    name = "groq"

    async def chat_completion(self, request, upstream_model, timeout=None):
        raise RuntimeError("boom")

    def chat_completion_stream(self, request, upstream_model, timeout=None):
        raise NotImplementedError
