import tomllib
from functools import lru_cache
from pathlib import Path
from typing import Literal
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

ROOT_DIR = Path(__file__).resolve().parent.parent


class ModelEntry(BaseModel):
    id: str
    provider: Literal["groq", "gemini"]
    upstream_model: str


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT_DIR / ".env", extra="ignore")

    groq_api_key: str
    gemini_api_key: str | None = None
    groq_base_url: str = "https://api.groq.com/openai/v1"
    request_timeout_seconds: float = 60.0
    models_file: Path = ROOT_DIR / "models.toml"

    admin_api_key: str = Field(min_length=24)

    postgres_user: str
    postgres_password: str
    postgres_db: str
    postgres_host: str = "localhost"
    postgres_port: int = 5432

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
    return models