"""Settings from environment variables (and .env in development)."""

from __future__ import annotations

import secrets
from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "Bakery"
    version: str = "0.1.0"
    environment: str = Field("dev", description="dev | test | staging | prod")
    database_url: str = "sqlite:///./dev.db"
    sql_echo: bool = False
    log_level: str = "INFO"
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])
    secret_key: str = Field("", description="JWT signing key; required outside dev/test")
    access_token_minutes: int = 15
    refresh_token_days: int = 7
    login_max_attempts: int = 5
    login_lockout_minutes: int = 15
    # Login lockout counts live in memory (per process) unless REDIS_URL is set, e.g. redis://redis:6379/0
    redis_url: str | None = None
    allow_registration: bool = True

    @property
    def is_dev(self) -> bool:
        return self.environment in ("dev", "test")

    @model_validator(mode="after")
    def _check(self) -> Settings:
        if not self.secret_key:
            if not self.is_dev:
                raise ValueError("SECRET_KEY must be set outside dev/test")
            # Dev/test only: a random key per process (tokens stop working after a restart).
            self.secret_key = secrets.token_urlsafe(48)
        if not self.is_dev and len(self.secret_key) < 32:
            raise ValueError("SECRET_KEY must be at least 32 characters")
        if not self.is_dev and "*" in self.cors_origins:
            raise ValueError("CORS_ORIGINS must list explicit origins outside dev/test")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # values come from the environment

