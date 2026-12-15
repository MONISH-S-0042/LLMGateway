import asyncio
import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from fastapi import FastAPI
from sqlalchemy import insert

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


@dataclass
class _Item:
    record: UsageRecord
    window_minutes: int
    created_at: datetime


def _tokens(record: UsageRecord) -> int:
    return record.total_tokens or (record.prompt_tokens or 0) + (record.completion_tokens or 0)


class UsageWriter:
    # Collects usage records in a queue and writes them in batches from one background task.

    def __init__(
        self,
        app: FastAPI,
        *,
        batch_size: int = 500,
        max_pending: int = 100_000,
        stop_timeout: float = 15.0,
    ):
        self.app = app
        self.batch_size = batch_size
        self.stop_timeout = stop_timeout
        self.queue: asyncio.Queue[_Item] = asyncio.Queue(maxsize=max_pending)
        self._task: asyncio.Task | None = None

    @property
    def pending(self) -> int:
        return self.queue.qsize()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="usage-writer")

    def submit(self, record: UsageRecord, window_minutes: int) -> None:
        try:
            self.queue.put_nowait(_Item(record, window_minutes, datetime.now(UTC)))
        except asyncio.QueueFull:
            metrics.USAGE_LOST.inc()
            logger.error("Usage queue is full; dropped the record for %s", record.request_id)

    async def drain(self) -> None:
        # wait until every record submitted so far has been written (or given up on)
        await self.queue.join()

    async def stop(self) -> None:
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self.queue.join(), self.stop_timeout)
        except TimeoutError:
            logger.error("Stopping with %d usage records still unwritten", self.pending)
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def _run(self) -> None:
        while True:
            batch = [await self.queue.get()]
            while len(batch) < self.batch_size:
                try:
                    batch.append(self.queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            try:
                await self._process(batch)
            except Exception:
                logger.exception("The usage writer failed on a batch of %d records", len(batch))
            finally:
                for _ in batch:
                    self.queue.task_done()

    async def _process(self, batch: list[_Item]) -> None:
        # counters first, then the rows: a budget rebuilt from the table must not see this batch
        await self._update_counters(batch)
        await self._insert(batch)

    async def _update_counters(self, batch: list[_Item]) -> None:
        totals: dict[tuple[int, int], list[int]] = {}
        for item in batch:
            record = item.record
            total = totals.setdefault((record.key_id, item.window_minutes), [0, 0])
            total[0] += _tokens(record)
            total[1] += record.cost_micro_usd
        for (key_id, window_minutes), (tokens, cost) in totals.items():
            try:
                await record_consumption(
                    self.app.state.redis,
                    self.app.state.session_factory,
                    key_id,
                    window_minutes,
                    tokens,
                    cost,
                )
            except Exception:
                logger.exception("Failed to update counters for key %s", key_id)

    async def _insert(self, batch: list[_Item]) -> None:
        rows = [asdict(item.record) | {"created_at": item.created_at} for item in batch]
        factory = self.app.state.session_factory
        try:
            async with factory() as session:
                await session.execute(insert(UsageLog), rows)
                await session.commit()
            return
        except Exception:
            logger.exception("Bulk insert of %d usage records failed; trying one by one", len(rows))

        # one bad row must not take the others with it
        lost = 0
        consecutive = 0
        for index, row in enumerate(rows):
            if consecutive >= 3:  # the database looks unavailable: stop trying
                lost += len(rows) - index
                break
            try:
                async with factory() as session:
                    await session.execute(insert(UsageLog), [row])
                    await session.commit()
                consecutive = 0
            except Exception:
                lost += 1
                consecutive += 1
        if lost:
            metrics.USAGE_LOST.inc(lost)
            logger.error("Lost %d of %d usage records", lost, len(rows))


def record_usage(app: FastAPI, record: UsageRecord, window_minutes: int) -> None:
    metrics.observe_request(app.state.catalog, record)
    app.state.usage_writer.submit(record, window_minutes)
