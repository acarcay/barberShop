"""Application settings.

Configuration is read from the process environment (and a local ``.env`` file
during development). Every setting has a working local default so that a fresh
clone boots with ``make up`` and nothing else; defaults that would be unsafe in
a deployed environment are rejected by :meth:`Settings._reject_unsafe_defaults`.
"""

from __future__ import annotations

import logging
from enum import StrEnum
from functools import lru_cache
from typing import Annotated, Any, Final, Self

from pydantic import (
    BeforeValidator,
    Field,
    PostgresDsn,
    RedisDsn,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

DEV_SECRET_KEY: Final = "insecure-dev-secret-key-change-me"  # noqa: S105 - deliberately public
"""Placeholder secret, usable locally and rejected in deployed environments."""

_ASYNC_DB_SCHEME: Final = "postgresql+asyncpg"


class Environment(StrEnum):
    """Deployment target the process is running in."""

    LOCAL = "local"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"

    @property
    def is_deployed(self) -> bool:
        """True for shared environments where dev-only defaults are unsafe."""
        return self in {Environment.STAGING, Environment.PRODUCTION}


def _split_csv(value: Any) -> Any:
    """Accept ``a,b,c`` in addition to a JSON array for list-valued settings."""
    if isinstance(value, str) and not value.strip().startswith("["):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


# NoDecode stops pydantic-settings JSON-decoding the raw value before the
# validator sees it. Without it a plain `CORS_ORIGINS=http://localhost:3000`
# in .env raises a JSONDecodeError at import — which is exactly what the
# .env.example this repo tells people to copy contains.
CommaSeparatedList = Annotated[list[str], NoDecode, BeforeValidator(_split_csv)]


class Settings(BaseSettings):
    """Typed, immutable view of the process environment."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
        validate_default=True,
    )

    # --- application ------------------------------------------------------
    PROJECT_NAME: str = "berber"
    API_V1_PREFIX: str = "/api/v1"
    ENVIRONMENT: Environment = Environment.LOCAL
    LOG_LEVEL: str = "INFO"
    DEBUG: bool = False

    # --- database ---------------------------------------------------------
    # Two credentials, deliberately. The application connects as a role that
    # owns nothing and is not a superuser, because PostgreSQL exempts both from
    # every RLS policy — connecting as the owner would leave the policies in
    # place but permanently inert. Migrations need the owning role precisely
    # because they alter the objects the application is forbidden to own.
    DATABASE_URL: PostgresDsn = PostgresDsn(
        f"{_ASYNC_DB_SCHEME}://berber_app:berber_app@localhost:5432/berber"
    )
    MIGRATION_DATABASE_URL: PostgresDsn = PostgresDsn(
        f"{_ASYNC_DB_SCHEME}://berber:berber@localhost:5432/berber"
    )
    DB_POOL_SIZE: int = Field(default=5, ge=1)
    DB_MAX_OVERFLOW: int = Field(default=10, ge=0)
    DB_POOL_RECYCLE_SECONDS: int = Field(default=1800, ge=60)
    DB_ECHO: bool = False

    # --- cache / queue ----------------------------------------------------
    REDIS_URL: RedisDsn = RedisDsn("redis://localhost:6379/0")

    # --- security ---------------------------------------------------------
    SECRET_KEY: SecretStr = SecretStr(DEV_SECRET_KEY)
    JWT_ALGORITHM: str = "HS256"
    # Short, because an access token cannot be revoked — it is valid until it
    # expires. The refresh token is the revocable half, so it is the one that
    # gets a long life.
    ACCESS_TOKEN_TTL_SECONDS: int = Field(default=900, ge=60)
    REFRESH_TOKEN_TTL_SECONDS: int = Field(default=60 * 60 * 24 * 30, ge=3600)

    # --- one-time codes ---------------------------------------------------
    OTP_TTL_SECONDS: int = Field(default=300, ge=60)
    OTP_LENGTH: int = Field(default=6, ge=4, le=10)
    OTP_MAX_ATTEMPTS: int = Field(default=5, ge=1)
    # Three sends per number per fifteen minutes. The number's owner is the one
    # who suffers a flood here, and they may never have visited the site.
    OTP_MAX_REQUESTS: int = Field(default=3, ge=1)
    OTP_REQUEST_WINDOW_SECONDS: int = Field(default=900, ge=60)

    # --- password reset ---------------------------------------------------
    PASSWORD_RESET_TTL_SECONDS: int = Field(default=3600, ge=300, le=86_400)
    PASSWORD_RESET_URL: str = "http://localhost:3000/sifre-sifirlama"  # noqa: S105 - a URL
    """Where the emailed link points. The token is appended as ``?token=``."""

    # --- rate limiting ----------------------------------------------------
    # Applied to every auth endpoint, keyed on the caller's IP. Generous, because
    # this bucket is shared by everyone behind one NAT — an office or a mobile
    # carrier — and the tight limits are the per-identifier ones next to each
    # flow. This one exists to bound a single source, not to protect an account.
    AUTH_IP_RATE_LIMIT: int = Field(default=60, ge=1)
    AUTH_IP_RATE_WINDOW_SECONDS: int = Field(default=300, ge=10)
    TRUST_PROXY_HEADERS: bool = False
    """Read the client IP from ``X-Forwarded-For``.

    Off by default and it must stay off unless a proxy you control rewrites the
    header: any client can send it, so trusting it where nothing strips it turns
    every IP-keyed limit into a suggestion.
    """

    # --- http -------------------------------------------------------------
    CORS_ORIGINS: CommaSeparatedList = Field(default_factory=list)
    REQUEST_ID_HEADER: str = "X-Request-ID"
    HEALTH_CHECK_TIMEOUT_SECONDS: float = Field(default=2.0, gt=0)

    @field_validator("LOG_LEVEL")
    @classmethod
    def _normalise_log_level(cls, value: str) -> str:
        level = value.upper()
        if level not in logging.getLevelNamesMapping():
            msg = f"Unknown LOG_LEVEL: {value!r}"
            raise ValueError(msg)
        return level

    @field_validator("DATABASE_URL", "MIGRATION_DATABASE_URL")
    @classmethod
    def _require_async_driver(cls, value: PostgresDsn) -> PostgresDsn:
        if value.scheme != _ASYNC_DB_SCHEME:
            msg = f"Database URLs must use the {_ASYNC_DB_SCHEME} driver, got {value.scheme!r}"
            raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def _reject_unsafe_defaults(self) -> Self:
        if self.ENVIRONMENT.is_deployed and self.SECRET_KEY.get_secret_value() == DEV_SECRET_KEY:
            msg = "SECRET_KEY must be set explicitly in staging and production"
            raise ValueError(msg)
        return self

    @property
    def database_dsn(self) -> str:
        """Application DSN — the unprivileged role RLS is enforced against."""
        return str(self.DATABASE_URL)

    @property
    def migration_dsn(self) -> str:
        """Owner DSN — used by Alembic only, never by the running application."""
        return str(self.MIGRATION_DATABASE_URL)

    def _application_credential(self, field: str) -> str:
        """Pull one credential field out of the (multi-host) application DSN."""
        hosts = self.DATABASE_URL.hosts()
        value = hosts[0].get(field) if hosts else None
        if not value:
            msg = f"DATABASE_URL must include a {field} for the application role"
            raise ValueError(msg)
        return str(value)

    @property
    def application_db_user(self) -> str:
        """Role name the application connects as."""
        return self._application_credential("username")

    @property
    def application_db_password(self) -> str:
        """Password the migration grants to the application role.

        Sourced from ``DATABASE_URL`` so there is one place to change it, and
        so a deployment cannot end up with a role whose password nobody holds.
        """
        return self._application_credential("password")

    @property
    def redis_dsn(self) -> str:
        """redis-py-ready connection URL."""
        return str(self.REDIS_URL)

    @property
    def docs_enabled(self) -> bool:
        """Interactive API docs are served everywhere except production."""
        return self.ENVIRONMENT is not Environment.PRODUCTION


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings singleton."""
    return Settings()
