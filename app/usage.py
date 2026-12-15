import asyncio
import logging
from dataclasses import asdict, dataclass

from fastapi import FastAPI

from app import metrics
from app.db.models import UsageLog
from app.limits import record_consumption

logger = logging.getLogger("gateway")


@dataclass
class UsageRecord:
    key_id: int
    team_id: int
    request_id: str
    model: str
    stream: bool
    status: str
    http_status: int
    provider: str | None = None
    upstream_model: str | None = None
    requested_model: str | None = None
    error_code: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    cost_micro_usd: int = 0
    latency_ms: int | None = None
    time_to_first_chunk_ms: int | None = None
    cache_status: str | None = None
    saved_micro_usd: int = 0
    cached_prompt_tokens: int = 0


async def _write(app: FastAPI, record: UsageRecord, window_minutes: int) -> None:
    tokens = record.total_tokens or (record.prompt_tokens or 0) + (record.completion_tokens or 0)
    try:
        await record_consumption(
            app.state.redis,
            app.state.session_factory,
            record.key_id,
            window_minutes,
            tokens,
            record.cost_micro_usd,
        )
    except Exception:
        logger.exception("Failed to update counters for request %s", record.request_id)

    try:
        async with app.state.session_factory() as session:
            session.add(UsageLog(**asdict(record)))
            await session.commit()
    except Exception:
        logger.exception("Failed to write usage record for request %s", record.request_id)


def record_usage(app: FastAPI, record: UsageRecord, window_minutes: int) -> None:
    metrics.observe_request(app.state.catalog, record)
    task = asyncio.create_task(_write(app, record, window_minutes))
    app.state.background_tasks.add(task)
    task.add_done_callback(app.state.background_tasks.discard)
