import json
import logging
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, Header, Request
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select

from app.config import get_settings
from app.db.models import VirtualKey
from app.errors import AuthenticationError, PermissionDeniedError
from app.security import KEY_PREFIX, hash_key

logger = logging.getLogger("gateway")


@dataclass(frozen=True)
class Caller:
    key_id: int
    key_name: str
    team_id: int
    team_name: str
    allowed_models: tuple[str, ...] | None
    rpm_limit: int | None
    token_limit: int | None
    token_window_minutes: int
    monthly_budget_micro_usd: int | None
    fail_open: bool
    cache_enabled: bool = False

    def allows(self, model_id: str) -> bool:
        return self.allowed_models is None or model_id in self.allowed_models

    def check_model(self, model_id: str) -> None:
        if not self.allows(model_id):
            raise PermissionDeniedError(
                f"This API key is not allowed to use model '{model_id}'", param="model"
            )


def _cache_key(key_hash: str) -> str:
    return f"auth:{key_hash}"


def _caller_from_cache(raw: str) -> Caller | None:
    try:
        data = json.loads(raw)
        expires_at = data["expires_at"]
        if expires_at is not None and expires_at <= time.time():
            return None
        fields = data["caller"]
        if fields["allowed_models"] is not None:
            fields["allowed_models"] = tuple(fields["allowed_models"])
        return Caller(**fields)
    except (ValueError, KeyError, TypeError):
        return None


async def invalidate_caller(redis: Redis, key_hash: str) -> None:
    try:
        await redis.delete(_cache_key(key_hash))
    except (RedisError, OSError) as exc:
        logger.warning("Could not clear cached auth entry; it will expire on its own: %s", exc)


async def get_caller(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> Caller:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.startswith(KEY_PREFIX):
        raise AuthenticationError("Missing or malformed API key")

    key_hash = hash_key(token)
    redis = request.app.state.redis
    ttl = get_settings().auth_cache_ttl_seconds

    if ttl > 0:
        try:
            raw = await redis.get(_cache_key(key_hash))
        except (RedisError, OSError):
            raw = None
        if raw is not None:
            cached = _caller_from_cache(raw)
            if cached is not None:
                request.state.caller = cached
                return cached

    async with request.app.state.session_factory() as session:
        key = await session.scalar(select(VirtualKey).where(VirtualKey.key_hash == key_hash))
        now = datetime.now(UTC)
        if (
            key is None
            or key.revoked_at is not None
            or (key.expires_at is not None and key.expires_at <= now)
        ):
            raise AuthenticationError("Invalid API key")

        caller = Caller(
            key_id=key.id,
            key_name=key.name,
            team_id=key.team_id,
            team_name=key.team.name,
            allowed_models=tuple(key.allowed_models) if key.allowed_models else None,
            rpm_limit=key.rpm_limit,
            token_limit=key.token_limit,
            token_window_minutes=(
                key.token_window_minutes or get_settings().default_token_window_minutes
            ),
            monthly_budget_micro_usd=key.monthly_budget_micro_usd,
            fail_open=key.fail_open,
            cache_enabled=key.cache_enabled,
        )
        expires_at = key.expires_at.timestamp() if key.expires_at else None

    if ttl > 0:
        payload = json.dumps({"caller": asdict(caller), "expires_at": expires_at})
        try:
            await redis.set(_cache_key(key_hash), payload, ex=ttl)
        except (RedisError, OSError):
            logger.debug("Could not cache auth entry for key %s", caller.key_id)

    request.state.caller = caller
    return caller


CallerDep = Annotated[Caller, Depends(get_caller)]
