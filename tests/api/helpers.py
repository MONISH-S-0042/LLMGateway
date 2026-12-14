# tests/api/helpers.py

import asyncio

import httpx
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select, text

from app.db.models import UsageLog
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
        # usage records are written by background tasks: wait until they are all done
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