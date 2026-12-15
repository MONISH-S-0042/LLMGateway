import tomllib
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

ROOT_DIR = Path(__file__).resolve().parent.parent


class ModelEntry(BaseModel):
    id: str
    provider: Literal["groq", "gemini"]
    upstream_model: str
    input_usd_per_million: float = Field(default=0, ge=0)
    output_usd_per_million: float = Field(default=0, ge=0)
    cached_input_usd_per_million: float | None = Field(default=None, ge=0)
    timeout_seconds: float | None = Field(default=None, gt=0, le=600)
    fallbacks: list[str] = Field(default_factory=list)


class AliasRule(BaseModel):
    use: str
    prompt_tokens_over: int | None = Field(default=None, gt=0)
    has_images: bool | None = None
    has_tools: bool | None = None
    wants_json: bool | None = None

    @model_validator(mode="after")
    def _needs_a_condition(self):
        conditions = (
            self.prompt_tokens_over,
            self.has_images,
            self.has_tools,
            self.wants_json,
        )
        if all(value is None for value in conditions):
            raise ValueError("a routing rule needs at least one condition")
        return self


class AliasEntry(BaseModel):
    name: str
    default: str
    rules: list[AliasRule] = Field(default_factory=list)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT_DIR / ".env", extra="ignore")

    groq_api_key: str
    gemini_api_key: str | None = None
    groq_base_url: str = "https://api.groq.com/openai/v1"
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    request_timeout_seconds: float = 60.0
    models_file: Path = ROOT_DIR / "models.toml"

    admin_api_key: str = Field(min_length=24)

    postgres_user: str
    postgres_password: str
    postgres_db: str
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    redis_url: str = "redis://localhost:6379/0"
    default_token_window_minutes: int = Field(default=360, ge=1, le=43200)
    auth_cache_ttl_seconds: int = Field(default=60, ge=0, le=3600)

    retry_max_attempts: int = Field(default=3, ge=1, le=10)
    retry_base_delay_seconds: float = Field(default=0.5, ge=0)
    retry_max_delay_seconds: float = Field(default=4.0, ge=0)

    breaker_failure_threshold: int = Field(default=5, ge=0, le=100)
    breaker_window_seconds: int = Field(default=60, ge=1)
    breaker_cooldown_seconds: int = Field(default=30, ge=1)

    cache_ttl_seconds: int = Field(default=3600, ge=1, le=604800)
    cache_max_entry_bytes: int = Field(default=262144, ge=1024)

    coalesce_wait_seconds: int = Field(default=60, ge=1, le=600)
    idempotency_ttl_seconds: int = Field(default=86400, ge=60, le=604800)

    @property
    def database_url(self) -> URL:
        return URL.create(
            "postgresql+asyncpg",
            username=self.postgres_user,
            password=self.postgres_password,
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()


def load_models(path: Path) -> list[ModelEntry]:
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    models = [ModelEntry(**item) for item in raw["models"]]
    ids = [m.id for m in models]
    if len(ids) != len(set(ids)):
        raise ValueError("models.toml contains duplicate model ids")
    known = set(ids)
    for m in models:
        for fallback in m.fallbacks:
            if fallback == m.id:
                raise ValueError(f"{m.id} lists itself as a fallback")
            if fallback not in known:
                raise ValueError(f"{m.id} has unknown fallback '{fallback}'")
    return models


def load_aliases(path: Path, model_ids: set[str]) -> list[AliasEntry]:
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    aliases = [AliasEntry(**item) for item in raw.get("aliases", [])]
    names = [a.name for a in aliases]
    if len(names) != len(set(names)):
        raise ValueError("models.toml contains duplicate alias names")
    for alias in aliases:
        if alias.name in model_ids:
            raise ValueError(f"alias '{alias.name}' has the same name as a model")
        for target in [alias.default, *(rule.use for rule in alias.rules)]:
            if target not in model_ids:
                raise ValueError(f"alias '{alias.name}' points to unknown model '{target}'")
    return aliases
