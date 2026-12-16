import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from redis.exceptions import RedisError
from sqlalchemy import text

from app import metrics
from app.admin import reports as admin_reports
from app.admin import routes as admin_routes
from app.admin.auth import require_admin
from app.breaker import CircuitBreaker
from app.coalesce import Inflight
from app.config import get_settings, load_aliases, load_models
from app.db.models import Base
from app.db.session import make_engine, make_session_factory
from app.errors import register_error_handlers
from app.middleware import RequestIdMiddleware
from app.providers.gemini import GeminiProvider
from app.providers.groq import GroqProvider
from app.redis_client import make_redis
from app.routes import chat, models
from app.usage import UsageWriter

logger = logging.getLogger("gateway")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    catalog = {entry.id: entry for entry in load_models(settings.models_file)}
    aliases = {a.name: a for a in load_aliases(settings.models_file, set(catalog))}

    for entry in catalog.values():
        if entry.input_usd_per_million == 0 and entry.output_usd_per_million == 0:
            logger.warning("Model %s has no price set; its cost will be recorded as 0", entry.id)

    app.state.background_tasks = set()
    engine = make_engine(settings.database_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    app.state.session_factory = make_session_factory(engine)

    redis_client = make_redis(settings.redis_url)
    app.state.breaker = CircuitBreaker(
        redis_client,
        failure_threshold=settings.breaker_failure_threshold,
        window_seconds=settings.breaker_window_seconds,
        cooldown_seconds=settings.breaker_cooldown_seconds,
    )
    app.state.inflight = Inflight(settings.coalesce_wait_seconds)
    writer = UsageWriter(app)
    app.state.usage_writer = writer
    try:
        await redis_client.ping()
    except (RedisError, OSError):
        logger.warning(
            "Redis is unreachable at startup; limit checks will follow each key's fail_open setting"
        )
    app.state.redis = redis_client

    try:
        async with httpx.AsyncClient(timeout=settings.request_timeout_seconds) as client:
            app.state.catalog = catalog
            app.state.aliases = aliases
            providers = {
                "groq": GroqProvider(client, settings.groq_api_key, settings.groq_base_url),
            }
            if settings.gemini_api_key:
                providers["gemini"] = GeminiProvider(
                    client, settings.gemini_api_key, settings.gemini_base_url
                )
            app.state.providers = providers
            writer.start()
            yield
    finally:
        await writer.stop()  # writes whatever is still queued
        if app.state.background_tasks:
            await asyncio.gather(*app.state.background_tasks, return_exceptions=True)
        await redis_client.aclose()
        await engine.dispose()


app = FastAPI(title="LLM Gateway", lifespan=lifespan)
app.add_middleware(RequestIdMiddleware)
register_error_handlers(app)
app.include_router(chat.router)
app.include_router(models.router)
app.include_router(admin_routes.router)
app.include_router(admin_reports.router)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/ready")
async def ready(request: Request) -> JSONResponse:
    checks: dict[str, str] = {}
    try:
        async with request.app.state.session_factory() as session:
            await session.execute(text("select 1"))
        checks["postgres"] = "ok"
    except Exception:
        checks["postgres"] = "unavailable"
    try:
        await request.app.state.redis.ping()
        checks["redis"] = "ok"
    except Exception:
        checks["redis"] = "unavailable"
    is_ready = all(value == "ok" for value in checks.values())
    return JSONResponse(
        {"status": "ready" if is_ready else "not_ready", **checks},
        status_code=200 if is_ready else 503,
    )


@app.get("/metrics", dependencies=[Depends(require_admin)], include_in_schema=False)
async def prometheus_metrics(request: Request) -> Response:
    await metrics.refresh_gauges(request.app)
    body, content_type = metrics.render()
    return Response(body, media_type=content_type)


app.mount("/ui", StaticFiles(directory=Path(__file__).parent / "ui", html=True), name="ui")
