import logging

from redis.asyncio import Redis
from redis.exceptions import RedisError

logger = logging.getLogger("gateway")

PROBE_TTL_SECONDS = 10


class CircuitBreaker:
    def __init__(
        self,
        redis: Redis,
        *,
        failure_threshold: int,
        window_seconds: int,
        cooldown_seconds: int,
    ):
        self.redis = redis
        self.threshold = failure_threshold
        self.window = window_seconds
        self.cooldown = cooldown_seconds

    @staticmethod
    def _key(model_id: str, part: str) -> str:
        return f"cb:{model_id}:{part}"

    async def allow(self, model_id: str) -> bool:
        if self.threshold <= 0:
            return True
        try:
            if await self.redis.exists(self._key(model_id, "open")):
                return False
            failures = int(await self.redis.get(self._key(model_id, "fails")) or 0)
            if failures >= self.threshold:
                claimed = await self.redis.set(
                    self._key(model_id, "probe"), 1, nx=True, ex=PROBE_TTL_SECONDS
                )
                return bool(claimed)
            return True
        except (RedisError, OSError):
            return True

    async def record_failure(self, model_id: str) -> None:
        if self.threshold <= 0:
            return
        fails_key = self._key(model_id, "fails")
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.incr(fails_key)
                pipe.expire(fails_key, self.window)
                pipe.delete(self._key(model_id, "probe"))
                failures = (await pipe.execute())[0]
            if failures >= self.threshold:
                await self.redis.set(self._key(model_id, "open"), 1, ex=self.cooldown)
                if failures == self.threshold:
                    logger.warning(
                        "Circuit opened for %s after %d failures; skipping it for %ds",
                        model_id,
                        failures,
                        self.cooldown,
                    )
        except (RedisError, OSError) as exc:
            logger.debug("Could not record failure for %s: %s", model_id, exc)

    async def record_success(self, model_id: str) -> None:
        if self.threshold <= 0:
            return
        try:
            await self.redis.delete(
                self._key(model_id, "fails"),
                self._key(model_id, "open"),
                self._key(model_id, "probe"),
            )
        except (RedisError, OSError) as exc:
            logger.debug("Could not record success for %s: %s", model_id, exc)
