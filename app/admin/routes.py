from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.auth import require_admin
from app.db.models import Team, VirtualKey
from app.db.session import get_session
from app.errors import ConflictError, InvalidRequestError, NotFoundError
from app.security import generate_key

router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)], tags=["admin"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]


class TeamCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class TeamOut(BaseModel):
    id: int
    name: str
    created_at: datetime
    key_count: int


class KeyCreate(BaseModel):
    team_id: int
    name: str = Field(min_length=1, max_length=100)
    allowed_models: list[str] | None = Field(default=None, min_length=1)
    expires_in_days: int | None = Field(default=None, gt=0)


class KeyOut(BaseModel):
    id: int
    team_id: int
    name: str
    key_prefix: str
    allowed_models: list[str] | None
    status: str
    expires_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime


class KeyCreated(KeyOut):
    key: str


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _key_out(key: VirtualKey) -> KeyOut:
    if key.revoked_at is not None:
        status = "revoked"
    elif key.expires_at is not None and key.expires_at <= _now():
        status = "expired"
    else:
        status = "active"
    return KeyOut(
        id=key.id,
        team_id=key.team_id,
        name=key.name,
        key_prefix=key.key_prefix,
        allowed_models=key.allowed_models,
        status=status,
        expires_at=key.expires_at,
        revoked_at=key.revoked_at,
        created_at=key.created_at,
    )


@router.post("/teams", status_code=201)
async def create_team(body: TeamCreate, session: SessionDep) -> TeamOut:
    team = Team(name=body.name)
    session.add(team)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise ConflictError(f"Team '{body.name}' already exists", param="name") from None
    return TeamOut(id=team.id, name=team.name, created_at=team.created_at, key_count=0)


@router.get("/teams")
async def list_teams(session: SessionDep) -> list[TeamOut]:
    teams = (await session.scalars(select(Team).order_by(Team.id))).all()
    return [
        TeamOut(id=t.id, name=t.name, created_at=t.created_at, key_count=len(t.keys))
        for t in teams
    ]


@router.post("/keys", status_code=201)
async def create_key(body: KeyCreate, request: Request, session: SessionDep) -> KeyCreated:
    team = await session.get(Team, body.team_id)
    if team is None:
        raise NotFoundError(f"Team {body.team_id} not found", param="team_id")

    for model_id in body.allowed_models or []:
        if model_id not in request.app.state.catalog:
            raise InvalidRequestError(f"Unknown model '{model_id}'", param="allowed_models")

    generated = generate_key()
    expires_at = _now() + timedelta(days=body.expires_in_days) if body.expires_in_days else None
    key = VirtualKey(
        team_id=team.id,
        name=body.name,
        key_prefix=generated.prefix,
        key_hash=generated.key_hash,
        allowed_models=body.allowed_models,
        expires_at=expires_at,
    )
    session.add(key)
    await session.commit()
    return KeyCreated(**_key_out(key).model_dump(), key=generated.full_key)


@router.get("/keys")
async def list_keys(session: SessionDep, team_id: int | None = None) -> list[KeyOut]:
    stmt = select(VirtualKey).order_by(VirtualKey.id)
    if team_id is not None:
        stmt = stmt.where(VirtualKey.team_id == team_id)
    keys = (await session.scalars(stmt)).all()
    return [_key_out(k) for k in keys]


@router.post("/keys/{key_id}/revoke")
async def revoke_key(key_id: int, session: SessionDep) -> KeyOut:
    key = await session.get(VirtualKey, key_id)
    if key is None:
        raise NotFoundError(f"Key {key_id} not found", param="key_id")
    if key.revoked_at is None:
        key.revoked_at = _now()
        await session.commit()
    return _key_out(key)