import logging
import math
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth import Caller
from app.db.models import UsageLog
from app.errors import BudgetExceededError, LimitsUnavailableError, RateLimitError

logger = logging.getLogger("gateway")

WINDOW_SECONDS = 60
MICRO = 1_000_000
BUDGET_KEY_TTL_SECONDS = 35 * 24 * 3600
SessionFactory = async_sessionmaker[AsyncSession]


@dataclass(frozen=True)
class RateLimitInfo:
    limit: int
    remaining: int
    reset_seconds: int

    def headers(self) -> dict[str, str]:
        return {
            "X-RateLimit-Limit-Requests": str(self.limit),
            "X-RateLimit-Remaining-Requests": str(self.remaining),
            "X-RateLimit-Reset-Requests": f"{self.reset_seconds}s",
        }


@dataclass(frozen=True)
class QuotaInfo:
    limit: int
    remaining: int

    def headers(self) -> dict[str, str]:
        return {
            "X-RateLimit-Limit-Tokens": str(self.limit),
            "X-RateLimit-Remaining-Tokens": str(self.remaining),
        }


def _allow_if_fail_open(caller: Caller, exc: Exception) -> None:
    if caller.fail_open:
        logger.warning(
            "Redis unavailable, allowing request for key %s: %s", caller.key_id, exc
        )
        return
    raise LimitsUnavailableError("Rate limiting is temporarily unavailable") from exc


_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local window_ms = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local member = ARGV[3]

local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)

redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window_ms)
local count = redis.call('ZCARD', key)
local allowed = 0
if count < limit then
  redis.call('ZADD', key, now, member)
  redis.call('PEXPIRE', key, window_ms)
  count = count + 1
  allowed = 1
end

local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
local reset_ms = window_ms
if oldest[2] then
  reset_ms = tonumber(oldest[2]) + window_ms - now
end
return {allowed, limit - count, reset_ms}
"""


async def check_request_limit(redis: Redis, caller: Caller) -> RateLimitInfo | None:
    if caller.rpm_limit is None:
        return None

    try:
        allowed, remaining, reset_ms = await redis.eval(
            _SLIDING_WINDOW_LUA,
            1,
            f"rl:{caller.key_id}:rpm",
            WINDOW_SECONDS * 1000,
            caller.rpm_limit,
            secrets.token_hex(8),
        )
    except (RedisError, OSError) as exc:
        _allow_if_fail_open(caller, exc)
        return None

    info = RateLimitInfo(
        limit=caller.rpm_limit,
        remaining=max(0, int(remaining)),
        reset_seconds=max(1, math.ceil(int(reset_ms) / 1000)),
    )
    if not allowed:
        raise RateLimitError(
            f"Rate limit of {caller.rpm_limit} requests per minute exceeded",
            headers={"Retry-After": str(info.reset_seconds), **info.headers()},
        )
    return info


def _bucket_layout(window_minutes: int) -> tuple[int, int]:
    bucket_minutes = max(1, math.ceil(window_minutes / 60))
    return bucket_minutes * 60, math.ceil(window_minutes / bucket_minutes)


async def check_token_quota(redis: Redis, caller: Caller) -> QuotaInfo | None:
    if caller.token_limit is None:
        return None

    bucket_seconds, num_buckets = _bucket_layout(caller.token_window_minutes)
    now = time.time()
    current = int(now // bucket_seconds)
    first = current - num_buckets + 1

    try:
        values = await redis.mget(
            [f"rl:{caller.key_id}:tok:{bucket}" for bucket in range(first, current + 1)]
        )
    except (RedisError, OSError) as exc:
        _allow_if_fail_open(caller, exc)
        return None

    used = sum(int(v) for v in values if v is not None)
    info = QuotaInfo(
        limit=caller.token_limit, remaining=max(0, caller.token_limit - used)
    )
    if used >= caller.token_limit:
        oldest = next(
            (first + i for i, v in enumerate(values) if v is not None), current
        )
        retry_after = max(1, int((oldest + num_buckets) * bucket_seconds - now))
        raise RateLimitError(
            f"Token quota of {caller.token_limit} tokens per "
            f"{caller.token_window_minutes} minutes is used up",
            code="token_quota_exceeded",
            headers={"Retry-After": str(retry_after), **info.headers()},
        )
    return info


def _month_key(key_id: int, now: datetime) -> str:
    return f"budget:{key_id}:{now:%Y-%m}"


async def _spent_in_postgres(
    session_factory: SessionFactory, key_id: int, now: datetime
) -> int:
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    async with session_factory() as session:
        total = await session.scalar(
            select(func.coalesce(func.sum(UsageLog.cost_micro_usd), 0)).where(
                UsageLog.key_id == key_id, UsageLog.created_at >= month_start
            )
        )
    return int(total or 0)


async def _ensure_month_counter(
    redis: Redis, session_factory: SessionFactory, key_id: int, now: datetime
) -> str:
    key = _month_key(key_id, now)
    if not await redis.exists(key):
        spent = await _spent_in_postgres(session_factory, key_id, now)
        await redis.set(key, spent, nx=True, ex=BUDGET_KEY_TTL_SECONDS)
    return key


async def check_budget(
    redis: Redis, session_factory: SessionFactory, caller: Caller
) -> None:
    if caller.monthly_budget_micro_usd is None:
        return

    now = datetime.now(UTC)
    try:
        key = await _ensure_month_counter(redis, session_factory, caller.key_id, now)
        spent = int(await redis.get(key) or 0)
    except (RedisError, OSError) as exc:
        _allow_if_fail_open(caller, exc)
        return

    if spent >= caller.monthly_budget_micro_usd:
        raise BudgetExceededError(
            f"Monthly budget of ${caller.monthly_budget_micro_usd / MICRO:.2f} is used up; "
            "it resets at the start of next month (UTC)"
        )


async def record_consumption(
    redis: Redis,
    session_factory: SessionFactory,
    key_id: int,
    window_minutes: int,
    tokens: int,
    cost_micro_usd: int,
) -> None:
    now = datetime.now(UTC)
    try:
        if tokens > 0:
            bucket_seconds, num_buckets = _bucket_layout(window_minutes)
            bucket_key = f"rl:{key_id}:tok:{int(time.time() // bucket_seconds)}"
            async with redis.pipeline(transaction=True) as pipe:
                pipe.incrby(bucket_key, tokens)
                pipe.expire(bucket_key, (num_buckets + 1) * bucket_seconds)
                await pipe.execute()
        if cost_micro_usd > 0:
            month_key = await _ensure_month_counter(redis, session_factory, key_id, now)
            await redis.incrby(month_key, cost_micro_usd)
    except (RedisError, OSError) as exc:
        logger.warning("Could not update usage counters for key %s: %s", key_id, exc)
