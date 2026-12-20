from enum import StrEnum
from functools import lru_cache
from typing import Annotated, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.core.rate_limit import RateLimit

# The example value from .env.example. Long enough to pass the length check, so it is
# refused by name in production: anyone who has read the repo can sign tokens with it.
PLACEHOLDER_JWT_SECRET = "change-me-to-a-long-random-string-of-at-least-32-chars"  # noqa: S105


class InsecureSettingsError(Exception):
    """Settings that must not be used, e.g. a weak secret or production with dev defaults.

    Deliberately not a ValueError: pydantic wraps ValueError in a ValidationError whose
    message repeats the input, which here includes JWT_SECRET_KEY and DATABASE_URL. Other
    exceptions pass through unchanged, so only this message reaches the startup logs.
    """


class Environment(StrEnum):
    LOCAL = "local"
    TEST = "test"
    PRODUCTION = "production"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    project_name: str = "Booking API"
    environment: Environment = Environment.LOCAL
    api_v1_prefix: str = "/api/v1"

    database_url: str = "postgresql+asyncpg://booking:booking@localhost:5432/booking"
    db_echo: bool = False
    db_pool_size: int = 5
    db_max_overflow: int = 10

    jwt_secret_key: SecretStr
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = Field(default=15, gt=0)
    refresh_token_expire_days: int = Field(default=7, gt=0)

    booking_min_minutes: int = Field(default=15, gt=0)
    booking_max_minutes: int = Field(default=480, gt=0)
    booking_max_days_ahead: int = Field(default=90, gt=0)

    cors_origins: Annotated[list[str], NoDecode] = []

    # Larger request bodies get 413 before they are read and parsed (default 1 MiB).
    max_request_body_bytes: int = Field(default=1_048_576, gt=0)

    # Brute-force protection for the auth endpoints. Counters live in process memory.
    rate_limit_enabled: bool = True
    rate_limit_max_keys_per_scope: int = Field(default=100_000, gt=0)
    # IPv6 clients are counted per network of this prefix length (one subscriber's /64).
    rate_limit_ipv6_prefix: int = Field(default=64, ge=32, le=128)
    rate_limit_login_per_ip: int = Field(default=10, gt=0)
    rate_limit_login_per_ip_window_seconds: int = Field(default=60, gt=0)
    # Failed logins per (account, client IP): the strict limit against guessing.
    rate_limit_login_per_account_ip: int = Field(default=5, gt=0)
    rate_limit_login_per_account_ip_window_seconds: int = Field(default=900, gt=0)
    # Logins per account from all IPs together: the looser cap against distributed guessing.
    rate_limit_login_per_account: int = Field(default=50, gt=0)
    rate_limit_login_per_account_window_seconds: int = Field(default=900, gt=0)
    rate_limit_register_per_ip: int = Field(default=5, gt=0)
    rate_limit_register_per_ip_window_seconds: int = Field(default=3600, gt=0)
    rate_limit_refresh_per_ip: int = Field(default=30, gt=0)
    rate_limit_refresh_per_ip_window_seconds: int = Field(default=60, gt=0)

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        if isinstance(value, str):
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return value

    @field_validator("jwt_secret_key")
    @classmethod
    def _secret_long_enough(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value()) < 32:
            raise InsecureSettingsError("JWT_SECRET_KEY must be at least 32 characters")
        return value

    @model_validator(mode="after")
    def _check_production(self) -> Self:
        """Refuse to start in production with settings that are only safe for development."""
        if self.environment != Environment.PRODUCTION:
            return self
        problems: list[str] = []
        if self.jwt_secret_key.get_secret_value() == PLACEHOLDER_JWT_SECRET:
            problems.append(
                "JWT_SECRET_KEY is still the placeholder from .env.example; generate a new one"
                ' with: python -c "import secrets; print(secrets.token_urlsafe(48))"'
            )
        if not self.cors_origins:
            problems.append(
                "CORS_ORIGINS must be set to the comma-separated origins allowed to call the API"
            )
        elif "*" in self.cors_origins:
            problems.append(
                "CORS_ORIGINS must list explicit origins, not '*'"
                " (CORS is configured with credentials allowed)"
            )
        if problems:
            raise InsecureSettingsError("Invalid production settings: " + "; ".join(problems))
        return self

    @property
    def docs_enabled(self) -> bool:
        """Serve /docs, /redoc and /openapi.json everywhere except production."""
        return self.environment != Environment.PRODUCTION

    @property
    def login_ip_rate_limit(self) -> RateLimit:
        return RateLimit(self.rate_limit_login_per_ip, self.rate_limit_login_per_ip_window_seconds)

    @property
    def login_account_ip_rate_limit(self) -> RateLimit:
        return RateLimit(
            self.rate_limit_login_per_account_ip,
            self.rate_limit_login_per_account_ip_window_seconds,
        )

    @property
    def login_account_rate_limit(self) -> RateLimit:
        return RateLimit(
            self.rate_limit_login_per_account, self.rate_limit_login_per_account_window_seconds
        )

    @property
    def register_ip_rate_limit(self) -> RateLimit:
        return RateLimit(
            self.rate_limit_register_per_ip, self.rate_limit_register_per_ip_window_seconds
        )

    @property
    def refresh_ip_rate_limit(self) -> RateLimit:
        return RateLimit(
            self.rate_limit_refresh_per_ip, self.rate_limit_refresh_per_ip_window_seconds
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()  # pyright: ignore[reportCallIssue]  # required values come from env / .env
