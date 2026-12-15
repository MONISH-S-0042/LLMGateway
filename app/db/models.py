from datetime import UTC, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, declarative_base, mapped_column, relationship

Base = declarative_base()


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Team(Base):
    __tablename__ = "teams"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False, unique=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)
    keys = relationship("VirtualKey", back_populates="team", lazy="selectin")


class VirtualKey(Base):
    __tablename__ = "virtual_keys"

    id = Column(Integer, primary_key=True, index=True)
    team_id = Column(Integer, ForeignKey("teams.id"), nullable=False, index=True)
    name = Column(String, nullable=False)
    key_prefix = Column(String, nullable=False)
    key_hash = Column(String, nullable=False, unique=True)
    allowed_models = Column(ARRAY(String), nullable=True)
    rpm_limit = Column(Integer, nullable=True)
    token_limit = Column(Integer, nullable=True)
    token_window_minutes = Column(Integer, nullable=True)
    monthly_budget_micro_usd = Column(BigInteger, nullable=True)
    fail_open = Column(Boolean, nullable=False, default=False, server_default=false())
    cache_enabled: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    expires_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)
    team = relationship("Team", back_populates="keys", lazy="selectin")


class UsageLog(Base):
    __tablename__ = "usage_logs"

    id = Column(BigInteger, primary_key=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)
    key_id = Column(Integer, ForeignKey("virtual_keys.id"), nullable=False)
    team_id = Column(Integer, ForeignKey("teams.id"), nullable=False)
    request_id = Column(String, nullable=False)
    model = Column(String, nullable=False)
    requested_model = Column(String, nullable=True)
    provider = Column(String, nullable=True)
    upstream_model = Column(String, nullable=True)
    stream = Column(Boolean, nullable=False, default=False)
    status = Column(String, nullable=False)
    http_status = Column(Integer, nullable=False)
    error_code = Column(String, nullable=True)
    prompt_tokens = Column(Integer, nullable=True)
    completion_tokens = Column(Integer, nullable=True)
    total_tokens = Column(Integer, nullable=True)
    cost_micro_usd = Column(BigInteger, nullable=False, default=0)
    latency_ms = Column(Integer, nullable=True)
    time_to_first_chunk_ms = Column(Integer, nullable=True)
    cache_status: Mapped[str | None] = mapped_column(String(20))
    saved_micro_usd: Mapped[int] = mapped_column(BigInteger, default=0, server_default=text("0"))
    cached_prompt_tokens: Mapped[int] = mapped_column(default=0, server_default=text("0"))
    __table_args__ = (
        Index("ix_usage_logs_key_created", "key_id", "created_at"),
        Index("ix_usage_logs_team_created", "team_id", "created_at"),
    )
