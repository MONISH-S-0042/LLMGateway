# tests/api/conftest.py

import copy

import httpx
import pytest
from sqlalchemy import text

from app.main import app
from app.providers.gemini import GeminiProvider
from app.providers.groq import GroqProvider
from fake_provider import server as fake_server
from tests.api.helpers import Gateway


def reset_fake_provider() -> None:
    fake_server.state.clear()
    fake_server.state.update(copy.deepcopy(fake_server.DEFAULTS))
    fake_server.stats.clear()


@pytest.fixture
async def gw():
    reset_fake_provider()
    async with app.router.lifespan_context(app):  # runs the app's real startup and shutdown
        upstream = httpx.AsyncClient(transport=httpx.ASGITransport(app=fake_server.app), timeout=30)
        app.state.providers = {
            "groq": GroqProvider(upstream, "fake-groq-key", "http://fake/v1"),
            "gemini": GeminiProvider(upstream, "fake-gemini-key", "http://fake/v1"),
        }

        async with app.state.session_factory() as session:
            await session.execute(
                text("truncate table usage_logs, virtual_keys, teams restart identity cascade")
            )
            await session.commit()
        await app.state.redis.flushdb()  # only Redis database 15, as the safety guard checked

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://gateway", timeout=30
        ) as client:
            yield Gateway(client, app)
        await upstream.aclose()
