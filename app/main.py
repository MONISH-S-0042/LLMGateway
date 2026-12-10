from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from app.config import get_settings, load_models
from app.errors import register_error_handlers
from app.providers.groq import GroqProvider
from app.db.session import make_engine, make_session_factory
from app.db.models import Base
from app.routes import chat, models
from app.admin import routes as admin_routes

@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    catalog = {entry.id: entry for entry in load_models(settings.models_file)}

    engine = make_engine(settings.database_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    app.state.session_factory = make_session_factory(engine)

    try:
        async with httpx.AsyncClient(timeout=settings.request_timeout_seconds) as client:
            app.state.catalog = catalog
            app.state.providers = {
                "groq": GroqProvider(client, settings.groq_api_key, settings.groq_base_url),
            }
            yield
    finally:
        await engine.dispose()


app = FastAPI(title="LLM Gateway", lifespan=lifespan)
register_error_handlers(app)
app.include_router(chat.router)
app.include_router(models.router)
app.include_router(admin_routes.router)

@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
