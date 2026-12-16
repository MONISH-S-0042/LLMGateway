import dataclasses
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.auth import require_admin
from app.auth import invalidate_caller
from app.cache import purge as purge_cache
from app.db.models import Team, VirtualKey
from app.db.session import get_session
from app.errors import ConflictError, InvalidRequestError, NotFoundError
from app.security import generate_key

router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)], tags=["admin"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
MICRO = 1_000_000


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
    rpm_limit: int | None = Field(default=None, gt=0)
    token_limit: int | None = Field(default=None, gt=0)
    token_window_minutes: int | None = Field(default=None, ge=1, le=43200)
    monthly_budget_usd: float | None = Field(default=None, gt=0)
    fail_open: bool = False
    cache_enabled: bool = False


class KeyUpdate(BaseModel):
    allowed_models: list[str] | None = Field(default=None, min_length=1)
    rpm_limit: int | None = Field(default=None, gt=0)
    token_limit: int | None = Field(default=None, gt=0)
    token_window_minutes: int | None = Field(default=None, ge=1, le=43200)
    monthly_budget_usd: float | None = Field(default=None, gt=0)
    fail_open: bool | None = None
    cache_enabled: bool | None = None


class KeyOut(BaseModel):
    id: int
    team_id: int
    name: str
    key_prefix: str
    allowed_models: list[str] | None
    rpm_limit: int | None
    token_limit: int | None
    token_window_minutes: int | None
    monthly_budget_micro_usd: int | None
    monthly_budget_usd: float | None
    fail_open: bool
    cache_enabled: bool
    status: str
    expires_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime


class KeyCreated(KeyOut):
    key: str


def _now() -> datetime:
    return datetime.now(UTC)


def _to_micro(usd: float) -> int:
    return max(1, round(usd * MICRO))


def _check_models(model_ids: list[str] | None, request: Request) -> None:
    for model_id in model_ids or []:
        if model_id not in request.app.state.catalog:
            raise InvalidRequestError(f"Unknown model '{model_id}'", param="allowed_models")


def _key_out(key: VirtualKey) -> KeyOut:
    if key.revoked_at is not None:
        status = "revoked"
    elif key.expires_at is not None and key.expires_at <= _now():
        status = "expired"
    else:
        status = "active"
    micro = key.monthly_budget_micro_usd
    return KeyOut(
        id=key.id,
        team_id=key.team_id,
        name=key.name,
        key_prefix=key.key_prefix,
        allowed_models=key.allowed_models,
        rpm_limit=key.rpm_limit,
        token_limit=key.token_limit,
        token_window_minutes=key.token_window_minutes,
        monthly_budget_micro_usd=micro,
        monthly_budget_usd=None if micro is None else micro / MICRO,
        fail_open=key.fail_open,
        cache_enabled=key.cache_enabled,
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
        TeamOut(id=t.id, name=t.name, created_at=t.created_at, key_count=len(t.keys)) for t in teams
    ]


@router.post("/keys", status_code=201)
async def create_key(body: KeyCreate, request: Request, session: SessionDep) -> KeyCreated:
    team = await session.get(Team, body.team_id)
    if team is None:
        raise NotFoundError(f"Team {body.team_id} not found", param="team_id")
    _check_models(body.allowed_models, request)

    generated = generate_key()
    expires_at = _now() + timedelta(days=body.expires_in_days) if body.expires_in_days else None
    key = VirtualKey(
        team_id=team.id,
        name=body.name,
        key_prefix=generated.prefix,
        key_hash=generated.key_hash,
        allowed_models=body.allowed_models,
        rpm_limit=body.rpm_limit,
        token_limit=body.token_limit,
        token_window_minutes=body.token_window_minutes,
        monthly_budget_micro_usd=(
            None if body.monthly_budget_usd is None else _to_micro(body.monthly_budget_usd)
        ),
        fail_open=body.fail_open,
        cache_enabled=body.cache_enabled,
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


@router.patch("/keys/{key_id}")
async def update_key(key_id: int, body: KeyUpdate, request: Request, session: SessionDep) -> KeyOut:
    key = await session.get(VirtualKey, key_id)
    if key is None:
        raise NotFoundError(f"Key {key_id} not found", param="key_id")

    if key.revoked_at is not None or (
        key.expires_at is not None and key.expires_at <= datetime.now(UTC)
    ):
        raise InvalidRequestError(f"Key {key_id} is expired or revoked", param="key_id")

    changes = body.model_dump(exclude_unset=True)
    for flag in ("fail_open", "cache_enabled"):
        if flag in changes and changes[flag] is None:
            raise InvalidRequestError(f"{flag} cannot be null", param=flag)
    _check_models(changes.get("allowed_models"), request)

    if "monthly_budget_usd" in changes:
        usd = changes.pop("monthly_budget_usd")
        key.monthly_budget_micro_usd = None if usd is None else _to_micro(usd)
    for field, value in changes.items():
        setattr(key, field, value)

    await session.commit()
    await invalidate_caller(request.app.state.redis, key.key_hash)
    return _key_out(key)


@router.post("/keys/{key_id}/revoke")
async def revoke_key(key_id: int, request: Request, session: SessionDep) -> KeyOut:
    key = await session.get(VirtualKey, key_id)
    if key is None:
        raise NotFoundError(f"Key {key_id} not found", param="key_id")
    if key.revoked_at is None:
        key.revoked_at = _now()
        await session.commit()
    await invalidate_caller(request.app.state.redis, key.key_hash)
    return _key_out(key)


@router.delete("/cache")
async def purge_cache_entries(request: Request, team_id: int | None = None) -> dict:
    return {"deleted": await purge_cache(request.app.state.redis, team_id)}


def _plain(obj):
    # works whether the entries are pydantic models or dataclasses
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if dataclasses.is_dataclass(obj):
        return dataclasses.asdict(obj)
    return obj


@router.get("/models")
async def admin_models(request: Request):
    state = request.app.state
    return {
        "providers": sorted(state.providers),
        "models": [_plain(entry) for entry in state.catalog.values()],
        "aliases": [_plain(alias) for alias in state.aliases.values()],
    }
