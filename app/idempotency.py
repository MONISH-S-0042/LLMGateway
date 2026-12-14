import hashlib
import json
import logging
import time

from app.errors import InvalidRequestError
from app.schemas import ChatCompletionRequest

logger = logging.getLogger("gateway.idempotency")

HEADER = "idempotency-key"
IN_PROGRESS_SECONDS = 300
MAX_KEY_LENGTH = 255


def read_header(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if not value or len(value) > MAX_KEY_LENGTH or not value.isprintable():
        raise InvalidRequestError(
            f"Idempotency-Key must be 1 to {MAX_KEY_LENGTH} printable characters",
            param="Idempotency-Key",
        )
    return value


def redis_key(key_id: int, idempotency_key: str) -> str:
    digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
    return f"idem:{key_id}:{digest}"


def fingerprint(request: ChatCompletionRequest) -> str:
    payload = request.model_dump(mode="json", exclude_none=True)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def claim(redis, rkey: str, fp: str) -> tuple[str, dict | None]:
    # "claimed": go ahead. "replay": a finished result exists. "in_progress": the first attempt
    # is still running. "mismatch": same key, different request. "unavailable": cannot tell
    marker = json.dumps({"state": "in_progress", "fingerprint": fp})
    try:
        for _ in range(2):
            if await redis.set(rkey, marker, nx=True, ex=IN_PROGRESS_SECONDS):
                return "claimed", None
            raw = await redis.get(rkey)
            if raw is None:
                continue  # it expired between the two calls: try to claim it again
            try:
                record = json.loads(raw)
            except ValueError:
                record = None
            if not isinstance(record, dict) or "fingerprint" not in record:
                return "unavailable", None
            if record["fingerprint"] != fp:
                return "mismatch", record
            if record.get("state") == "done":
                return "replay", record
            return "in_progress", record
    except Exception:
        logger.warning("idempotency check failed", exc_info=True)
    return "unavailable", None


async def complete(
    redis,
    rkey: str,
    fp: str,
    body: dict,
    headers: dict[str, str],
    cost_micro_usd: int,
    ttl_seconds: int,
    max_bytes: int,
) -> None:
    record = {
        "state": "done",
        "fingerprint": fp,
        "body": body,
        "headers": headers,
        "cost_micro_usd": cost_micro_usd,
        "completed_at": time.time(),
    }
    payload = json.dumps(record, separators=(",", ":"), ensure_ascii=False)
    try:
        if len(payload.encode("utf-8")) > max_bytes:
            await redis.delete(rkey)  # too big to keep: a retry will simply run again
        else:
            await redis.set(rkey, payload, ex=ttl_seconds)
    except Exception:
        logger.warning("could not store the idempotent result", exc_info=True)


async def abandon(redis, rkey: str) -> None:
    try:
        await redis.delete(rkey)
    except Exception:
        logger.warning("could not release the idempotency claim", exc_info=True)
