# tests/api/helpers.py

import asyncio
import contextlib
import json

import httpx
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select, text

from app.db.models import UsageLog
from app.errors import ProviderError
from app.providers.base import Provider
from app.schemas import ChatCompletionResponse
from fake_provider import server as fake_server

ADMIN_KEY = "test-admin-key-0123456789abcdef"
ADMIN = {"Authorization": f"Bearer {ADMIN_KEY}"}


def bearer(key: str | None) -> dict[str, str]:
    return {} if key is None else {"Authorization": f"Bearer {key}"}


class _FailingPipeline:
    async def __aenter__(self):
        raise RedisConnectionError("redis is down")

    async def __aexit__(self, *exc):
        return False


class BrokenRedis:
    # stands in for app.state.redis: every command fails like a dead connection
    def pipeline(self, *args, **kwargs):
        return _FailingPipeline()

    def __getattr__(self, name):
        async def fail(*args, **kwargs):
            raise RedisConnectionError("redis is down")

        return fail


class Gateway:
    # everything a test needs to talk to the running app, the fake provider and the databases
    def __init__(self, client: httpx.AsyncClient, application):
        self.client = client
        self.app = application
        self._team_id: int | None = None

    @property
    def redis(self):
        return self.app.state.redis

    async def redis_keys(self, pattern: str) -> list[str]:
        return sorted([key async for key in self.redis.scan_iter(pattern)])

    async def redis_now_ms(self) -> int:
        seconds, micros = await self.redis.time()
        return int(seconds) * 1000 + int(micros) // 1000

    async def chat_settled(self, key, **kwargs) -> httpx.Response:
        # like chat(), but waits until the background counters and the usage record are written
        response = await self.chat(key, **kwargs)
        await self.drain()
        return response

    # ----- admin shortcuts -----

    async def create_team(self, name: str = "test-team") -> dict:
        response = await self.client.post("/admin/teams", json={"name": name}, headers=ADMIN)
        assert response.status_code == 201, response.text
        return response.json()

    async def create_key(self, **fields) -> dict:
        if "team_id" not in fields:
            if self._team_id is None:
                self._team_id = (await self.create_team())["id"]
            fields["team_id"] = self._team_id
        fields.setdefault("name", "test-key")
        response = await self.client.post("/admin/keys", json=fields, headers=ADMIN)
        assert response.status_code == 201, response.text
        return response.json()

    # ----- gateway calls -----

    async def chat(self, key, model="groq/fast", content="hello there", **extra) -> httpx.Response:
        body = {"model": model, "messages": [{"role": "user", "content": content}], **extra}
        return await self.client.post("/v1/chat/completions", json=body, headers=bearer(key))

    # ----- the fake provider -----

    def set_fake(self, **changes) -> None:
        unknown = set(changes) - set(fake_server.DEFAULTS)
        assert not unknown, f"unknown fake settings: {unknown}"
        fake_server.state.update(changes)

    @property
    def fake_stats(self):
        return fake_server.stats

    # ----- the databases -----
    async def drain(self) -> None:
        # usage records go through the writer's queue, cache writes are background tasks
        await self.app.state.usage_writer.drain()
        pending = list(self.app.state.background_tasks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def usage_rows(self) -> list[UsageLog]:
        await self.drain()
        async with self.app.state.session_factory() as session:
            result = await session.scalars(select(UsageLog).order_by(UsageLog.id))
            return list(result.all())

    async def sql(self, statement: str, **params) -> None:
        async with self.app.state.session_factory() as session:
            await session.execute(text(statement), params)
            await session.commit()

    async def scalar(self, statement: str, **params):
        async with self.app.state.session_factory() as session:
            return await session.scalar(text(statement), params)

    async def row(self, statement: str, **params) -> dict | None:
        async with self.app.state.session_factory() as session:
            result = await session.execute(text(statement), params)
            found = result.mappings().first()
            return dict(found) if found else None

    async def post_chat(self, key: str, body: dict, headers: dict | None = None) -> httpx.Response:
        return await self.client.post(
            "/v1/chat/completions",
            json=body,
            headers={"Authorization": f"Bearer {key}", **(headers or {})},
        )


def sse_events(text: str) -> tuple[list[dict], bool]:
    # parse a streamed body into its JSON events and whether the final [DONE] arrived
    events, done = [], False
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            done = True
        else:
            events.append(json.loads(data))
    return events, done


def ok_response(model: str) -> ChatCompletionResponse:
    return ChatCompletionResponse(
        id="stub-1",
        created=1,
        model=model,
        choices=[
            {
                "index": 0,
                "message": {"role": "assistant", "content": "stub answer"},
                "finish_reason": "stop",
            }
        ],
        usage={"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
    )


class FlakyThenOk(Provider):
    # fails with a retryable 503-style error a set number of times, then answers
    name = "groq"

    def __init__(self, failures: int):
        self.failures_left = failures
        self.calls = 0

    async def chat_completion(self, request, upstream_model, timeout=None):
        self.calls += 1
        if self.failures_left > 0:
            self.failures_left -= 1
            raise ProviderError("Groq error 503", retryable=True)
        return ok_response(request.model)

    def chat_completion_stream(self, request, upstream_model, timeout=None):
        raise NotImplementedError


class DropsMidStream(Provider):
    # sends one chunk and then fails, like a connection that drops during an answer
    name = "groq"

    async def chat_completion(self, request, upstream_model, timeout=None):
        raise NotImplementedError

    async def chat_completion_stream(self, request, upstream_model, timeout=None):
        yield {
            "id": "stub",
            "object": "chat.completion.chunk",
            "model": request.model,
            "choices": [{"index": 0, "delta": {"content": "Hel"}, "finish_reason": None}],
        }
        raise ProviderError("Lost connection to Groq")


@contextlib.asynccontextmanager
async def redis_down(gw):
    # for the duration of the block, every Redis command made by the app fails
    real = gw.app.state.redis
    gw.app.state.redis = BrokenRedis()
    try:
        yield
    finally:
        await gw.drain()  # background writes must finish while Redis is still the broken one
        gw.app.state.redis = real
