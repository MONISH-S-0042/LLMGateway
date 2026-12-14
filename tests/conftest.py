# tests/conftest.py

import os
from pathlib import Path

import pytest

# These lines run before any test file is imported, so the app reads test settings.
os.environ["POSTGRES_DB"] = "gateway_test"  # a separate database, never the development one
os.environ["POSTGRES_HOST"] = "127.0.0.1"  # Compose publishes Postgres on the host's localhost
os.environ["REDIS_URL"] = "redis://127.0.0.1:6379/15"  # Redis database number 15
os.environ["ADMIN_API_KEY"] = "test-admin-key-0123456789abcdef"  # fake secrets, safe to commit
os.environ["GROQ_API_KEY"] = "test-groq-key"
os.environ["GEMINI_API_KEY"] = "test-gemini-key"
os.environ["RETRY_BASE_DELAY_SECONDS"] = "0.001"  # make retries instant in tests
os.environ["RETRY_MAX_DELAY_SECONDS"] = "0.005"
os.environ["AUTH_CACHE_TTL_SECONDS"] = "0"  # no auth caching, so tests see changes at once
os.environ["MODELS_FILE"] = str(Path(__file__).parent / "models.test.toml")


def pytest_sessionstart(session):
    from app.config import get_settings

    settings = get_settings()
    safe_db = settings.postgres_db.endswith("_test")
    safe_redis = settings.redis_url.endswith("/15")
    if not (safe_db and safe_redis):
        pytest.exit("Refusing to run: tests must use a *_test database and Redis db 15", 2)
