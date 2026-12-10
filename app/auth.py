from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Annotated

from fastapi import Depends, Header, Request
from sqlalchemy import select

from app.db.models import VirtualKey
from app.errors import AuthenticationError, PermissionDeniedError
from app.security import KEY_PREFIX, hash_key


@dataclass(frozen=True)
class Caller:
    key_id: int
    key_name: str
    team_id: int
    team_name: str
    allowed_models: tuple[str, ...] | None

    def allows(self, model_id: str) -> bool:
        return self.allowed_models is None or model_id in self.allowed_models

    def check_model(self, model_id: str) -> None:
        if not self.allows(model_id):
            raise PermissionDeniedError(
                f"This API key is not allowed to use model '{model_id}'", param="model"
            )


async def get_caller(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> Caller:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.startswith(KEY_PREFIX):
        raise AuthenticationError("Missing or malformed API key")

    async with request.app.state.session_factory() as session:
        key = await session.scalar(
            select(VirtualKey).where(VirtualKey.key_hash == hash_key(token))
        )
        now = datetime.now(timezone.utc)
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
        )

    request.state.caller = caller
    return caller


CallerDep = Annotated[Caller, Depends(get_caller)]