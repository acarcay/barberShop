"""Settings validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import DEV_SECRET_KEY, Environment, Settings


def _settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "SECRET_KEY": "a-real-secret",
        "DATABASE_URL": "postgresql+asyncpg://u:p@localhost:5432/db",
        "REDIS_URL": "redis://localhost:6379/0",
    }
    return Settings(**{**base, **overrides})  # type: ignore[arg-type]


def test_local_defaults_are_usable() -> None:
    settings = _settings(ENVIRONMENT="local")

    assert settings.ENVIRONMENT is Environment.LOCAL
    assert settings.database_dsn.startswith("postgresql+asyncpg://")
    assert settings.docs_enabled is True


def test_production_rejects_the_dev_secret() -> None:
    with pytest.raises(ValidationError, match="SECRET_KEY"):
        _settings(ENVIRONMENT="production", SECRET_KEY=DEV_SECRET_KEY)


def test_production_hides_the_docs() -> None:
    assert _settings(ENVIRONMENT="production").docs_enabled is False


def test_a_synchronous_driver_is_rejected() -> None:
    with pytest.raises(ValidationError, match="asyncpg"):
        _settings(DATABASE_URL="postgresql://u:p@localhost:5432/db")


def test_log_level_is_normalised() -> None:
    assert _settings(LOG_LEVEL="debug").LOG_LEVEL == "DEBUG"


def test_unknown_log_level_is_rejected() -> None:
    with pytest.raises(ValidationError, match="LOG_LEVEL"):
        _settings(LOG_LEVEL="chatty")


def test_cors_origins_accept_a_comma_separated_string() -> None:
    settings = _settings(CORS_ORIGINS="http://a.test, http://b.test")

    assert settings.CORS_ORIGINS == ["http://a.test", "http://b.test"]


def test_the_secret_is_not_printed() -> None:
    assert "a-real-secret" not in repr(_settings())
