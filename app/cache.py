import asyncio
import hashlib
import json
import logging
import time

from fastapi import FastAPI

from app.schemas import ChatCompletionRequest

logger = logging.getLogger("gateway.cache")

CACHE_VERSION = 1
IGNORED_FIELDS = ("user", "metadata")  # these never change the answer


def decide(enabled: bool, request: ChatCompletionRequest, header: str | None) -> str | None:
    # None: the cache is not in play, "bypass": in play but skipped, "use": look up and store
    if not enabled or request.temperature != 0:
        return None
    if getattr(request, "n", None) not in (None, 1):
        return None
    if (header or "").strip().lower() == "bypass":
        return "bypass"
    return "use"


def cache_key(team_id: int, model_id: str, request: ChatCompletionRequest) -> str:
    payload = request.model_dump(mode="json", exclude_none=True)
    for name in IGNORED_FIELDS:
        payload.pop(name, None)
    payload["model"] = model_id
    payload["stream"] = bool(payload.get("stream"))
    canonical = json.dumps(
        {"v": CACHE_VERSION, "request": payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"cache:{team_id}:{digest}"


def response_entry(
    body: dict, *, model: str, provider: str, upstream_model: str, cost_micro_usd: int
) -> dict | None:
    choices = body.get("choices") or []
    if len(choices) != 1 or choices[0].get("finish_reason") != "stop":
        return None
    return {
        "v": CACHE_VERSION,
        "stream": False,
        "body": body,
        "model": model,
        "provider": provider,
        "upstream_model": upstream_model,
        "cost_micro_usd": cost_micro_usd,
        "stored_at": time.time(),
    }


class StreamRecorder:
    # collects the chunks of a streamed answer so a complete, clean one can be cached

    def __init__(self, max_bytes: int):
        self.max_bytes = max_bytes
        self.chunks: list[dict] = []
        self.size = 0
        self.finish_reason: str | None = None
        self.has_usage = False
        self.discard = False

    def add(self, chunk: dict) -> None:
        if self.discard:
            return
        self.size += len(json.dumps(chunk, separators=(",", ":")))
        if self.size > self.max_bytes:
            self.fail()  # too big to cache: stop collecting and free the memory
            return
        self.chunks.append(chunk)
        for choice in chunk.get("choices") or []:
            if choice.get("finish_reason"):
                self.finish_reason = choice["finish_reason"]
        if chunk.get("usage"):
            self.has_usage = True

    def fail(self) -> None:
        self.discard = True
        self.chunks = []

    def entry(
        self, *, model: str, provider: str, upstream_model: str, cost_micro_usd: int
    ) -> dict | None:
        if self.discard or not self.chunks:
            return None
        if self.finish_reason != "stop" or not self.has_usage:
            return None
        return {
            "v": CACHE_VERSION,
            "stream": True,
            "chunks": self.chunks,
            "model": model,
            "provider": provider,
            "upstream_model": upstream_model,
            "cost_micro_usd": cost_micro_usd,
            "stored_at": time.time(),
        }


def age_seconds(entry: dict) -> int:
    return max(0, int(time.time() - entry.get("stored_at", time.time())))


async def get_entry(redis, key: str) -> dict | None:
    try:
        raw = await redis.get(key)
    except Exception:
        logger.warning("cache lookup failed", exc_info=True)
        return None
    if raw is None:
        return None
    try:
        entry = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(entry, dict) or entry.get("v") != CACHE_VERSION:
        return None
    return entry


async def put_entry(redis, key: str, entry: dict, ttl_seconds: int, max_bytes: int) -> bool:
    payload = json.dumps(entry, separators=(",", ":"), ensure_ascii=False)
    if len(payload.encode("utf-8")) > max_bytes:
        return False
    try:
        await redis.set(key, payload, ex=ttl_seconds)
    except Exception:
        logger.warning("cache store failed", exc_info=True)
        return False
    return True


async def purge(redis, team_id: int | None = None) -> int:
    pattern = "cache:*" if team_id is None else f"cache:{team_id}:*"
    deleted = 0
    batch: list[str] = []
    async for key in redis.scan_iter(match=pattern, count=500):
        batch.append(key)
        if len(batch) >= 500:
            deleted += await redis.unlink(*batch)
            batch = []
    if batch:
        deleted += await redis.unlink(*batch)
    return deleted


def store_later(app: FastAPI, key: str, entry: dict, ttl_seconds: int, max_bytes: int) -> None:
    # same pattern as record_usage: a background task the app waits for at shutdown
    task = asyncio.create_task(put_entry(app.state.redis, key, entry, ttl_seconds, max_bytes))
    app.state.background_tasks.add(task)
    task.add_done_callback(app.state.background_tasks.discard)
