from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.auth import require_admin
from app.db.models import UsageLog
from app.db.session import get_session
from app.errors import InvalidRequestError

router = APIRouter(
    prefix="/admin", dependencies=[Depends(require_admin)], tags=["admin"]
)

SessionDep = Annotated[AsyncSession, Depends(get_session)]
GroupBy = Literal["model", "key", "team", "day"]
MICRO = 1_000_000

COST_SUM = func.coalesce(func.sum(UsageLog.cost_micro_usd), 0)


class UsageStats(BaseModel):
    requests: int
    errors: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_micro_usd: int
    cost_usd: float
    avg_latency_ms: int | None


class UsageGroup(UsageStats):
    group: str


class UsageReport(BaseModel):
    since: datetime
    until: datetime
    group_by: str
    totals: UsageStats
    groups: list[UsageGroup]


def _aggregates():
    return [
        func.count().label("requests"),
        func.coalesce(
            func.sum(case((UsageLog.status == "error", 1), else_=0)), 0
        ).label("errors"),
        func.coalesce(func.sum(UsageLog.prompt_tokens), 0).label("prompt_tokens"),
        func.coalesce(func.sum(UsageLog.completion_tokens), 0).label(
            "completion_tokens"
        ),
        func.coalesce(func.sum(UsageLog.total_tokens), 0).label("total_tokens"),
        COST_SUM.label("cost_micro_usd"),
        func.avg(UsageLog.latency_ms).label("avg_latency_ms"),
    ]


def _stats_fields(row) -> dict:
    cost = int(row.cost_micro_usd)
    return {
        "requests": row.requests,
        "errors": int(row.errors),
        "prompt_tokens": int(row.prompt_tokens),
        "completion_tokens": int(row.completion_tokens),
        "total_tokens": int(row.total_tokens),
        "cost_micro_usd": cost,
        "cost_usd": cost / MICRO,
        "avg_latency_ms": None
        if row.avg_latency_ms is None
        else round(float(row.avg_latency_ms)),
    }


def _group_column(group_by: str):
    if group_by == "model":
        return UsageLog.model
    if group_by == "key":
        return UsageLog.key_id
    if group_by == "team":
        return UsageLog.team_id
    return func.date_trunc("day", func.timezone("UTC", UsageLog.created_at))


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


@router.get("/usage")
async def usage_report(
    session: SessionDep,
    group_by: GroupBy = "model",
    team_id: int | None = None,
    key_id: int | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> UsageReport:
    now = datetime.now(UTC)
    since = _aware(since) or now.replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    until = _aware(until) or now
    if since >= until:
        raise InvalidRequestError("'since' must be earlier than 'until'", param="since")

    filters = [UsageLog.created_at >= since, UsageLog.created_at < until]
    if team_id is not None:
        filters.append(UsageLog.team_id == team_id)
    if key_id is not None:
        filters.append(UsageLog.key_id == key_id)

    totals_row = (await session.execute(select(*_aggregates()).where(*filters))).one()

    group_col = _group_column(group_by)
    order = group_col if group_by == "day" else COST_SUM.desc()
    rows = (
        await session.execute(
            select(group_col.label("grp"), *_aggregates())
            .where(*filters)
            .group_by(group_col)
            .order_by(order)
        )
    ).all()

    groups = [
        UsageGroup(
            group=row.grp.date().isoformat() if group_by == "day" else str(row.grp),
            **_stats_fields(row),
        )
        for row in rows
    ]
    return UsageReport(
        since=since,
        until=until,
        group_by=group_by,
        totals=UsageStats(**_stats_fields(totals_row)),
        groups=groups,
    )
