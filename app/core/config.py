import ipaddress
import re
from enum import StrEnum
from functools import lru_cache
from typing import Annotated, Self
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.core.rate_limit import RateLimit

MIN_JWT_SECRET_LENGTH = 32

# The example value from .env.example. Long enough to pass the length check, so it is
# refused by name: anyone who has read the repo can sign tokens with it.
PLACEHOLDER_JWT_SECRET = "change-me-to-a-long-random-string-of-at-least-32-chars"  # noqa: S105

# Every JWT secret committed to this repository, now or in its history (.env.example, CI,
# tests). They are public, so they are refused everywhere except ENVIRONMENT=test.
# tests/unit/test_production_config.py fails if a secret is committed without being listed.
KNOWN_PUBLIC_JWT_SECRETS = frozenset(
    {
        PLACEHOLDER_JWT_SECRET,
        "ci-only-secret-key-that-is-long-enough-1234567890",
        "test-only-secret-key-that-is-definitely-long-enough",
        "unit-test-secret-key-that-is-long-enough",
    }
)

KEYGEN_HINT = 'generate one with: python -c "import secrets; print(secrets.token_urlsafe(48))"'


class InsecureSettingsError(Exception):
    """Settings that must not be used, e.g. a weak secret or production with dev defaults.

    Its message names the problems but never the values. Settings also sets
    hide_input_in_errors, so pydantic's own ValidationErrors (missing or malformed values)
    do not repeat the input either: it can include JWT_SECRET_KEY and DATABASE_URL.
    """


def normalize_secret(value: str) -> str:
    """The secret without surrounding whitespace or one pair of matching quotes.

    Used only to check the secret: some env-file loaders keep the quotes in
    JWT_SECRET_KEY="...", and a quoted copy of a known secret must still be recognised.
    """
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    return value


DEFAULT_PORTS = {"http": 80, "https": 443}
# DNS-style hostname: ASCII letters, digits, '-' and '_' in non-empty dot-separated labels.
_HOSTNAME = re.compile(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*")
_IPV4_LAST_LABEL = re.compile(r"[0-9]+|0x[0-9a-f]*")


def _canonical_host(host: str) -> str | None:
    """The host as a browser writes it in the Origin header, or None if it is not valid.

    `host` is urlsplit's lowercased hostname. IP addresses are compared in their canonical
    form (browsers rewrite e.g. 0x7f.0.0.1 or [0:0::1]); names must already be ASCII
    (punycode for internationalized domains).
    """
    if ":" in host:
        try:
            return f"[{ipaddress.IPv6Address(host).compressed}]" if "%" not in host else None
        except ValueError:
            return None
    # As in the URL standard, a host whose last label is numeric is an IPv4 address.
    if _IPV4_LAST_LABEL.fullmatch(host.rsplit(".", 1)[-1]):
        try:
            return str(ipaddress.IPv4Address(host))
        except ValueError:
            return None
    return host if _HOSTNAME.fullmatch(host) else None


def cors_origin_problem(origin: str) -> str | None:
    """Why this CORS origin is refused in production, or None if it is a valid origin.

    Starlette compares origins as exact strings and the API allows credentials, so each
    entry must be written exactly as a browser sends it in the Origin header: lowercase
    scheme://host[:port], with no default port, path or trailing slash. Anything else
    never matches (CORS silently fails) or is unsafe.
    """
    if origin == "*":
        return "'*' is not allowed (CORS is configured with credentials allowed)"
    if origin.lower() == "null":
        return "'null' is not allowed (sandboxed and file:// pages send Origin: null)"
    if "*" in origin:
        return f"{origin!r} contains '*'; wildcards are not supported, list each origin"
    try:
        parts = urlsplit(origin)
        port = parts.port
    except ValueError:
        return f"{origin!r} is not a valid origin"
    if parts.scheme not in DEFAULT_PORTS or not parts.hostname:
        return f"{origin!r} must be scheme://host[:port] with scheme http or https"
    if parts.path or parts.query or parts.fragment or "?" in origin or "#" in origin:
        return f"{origin!r} must not have a path, query or trailing slash"
    if parts.username is not None or parts.password is not None:
        return f"{origin!r} must not contain credentials"
    if not parts.hostname.isascii():
        return f"{origin!r} has a non-ASCII host; write it in punycode (xn--...)"
    host = _canonical_host(parts.hostname)
    if host is None:
        return f"{origin!r} does not have a valid host name or IP address"
    if port == 0:
        return f"{origin!r} has an invalid port"
    canonical = f"{parts.scheme}://{host}"
    if port is not None and port != DEFAULT_PORTS[parts.scheme]:
        canonical += f":{port}"
    if origin == canonical:
        return None
    if port == DEFAULT_PORTS[parts.scheme]:
        return f"{origin!r} must leave out the default port {port}, as browsers do"
    if origin.lower() == canonical:
        return f"{origin!r} must be lowercase, as browsers send it"
    return f"{origin!r} is not written as browsers send it; use {canonical!r}"


class Environment(StrEnum):
    LOCAL = "local"
    TEST = "test"
    PRODUCTION = "production"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # Validation errors must not repeat the input: it can hold secrets and DATABASE_URL.
        hide_input_in_errors=True,
    )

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

    @model_validator(mode="after")
    def _check_settings(self) -> Self:
        """Refuse unsafe settings, reporting every problem at once and never the values."""
        problems = self._secret_problems() + self._production_problems()
        if problems:
            raise InsecureSettingsError("Invalid settings: " + "; ".join(problems))
        return self

    def _secret_problems(self) -> list[str]:
        # Checked in normalized form; the key used for signing is left exactly as configured.
        secret = normalize_secret(self.jwt_secret_key.get_secret_value())
        if len(secret) < MIN_JWT_SECRET_LENGTH:
            return [
                f"JWT_SECRET_KEY must be at least {MIN_JWT_SECRET_LENGTH} characters; {KEYGEN_HINT}"
            ]
        # Tests sign tokens with the committed test secrets; nothing else may use them.
        if self.environment != Environment.TEST and secret in KNOWN_PUBLIC_JWT_SECRETS:
            return [
                "JWT_SECRET_KEY is a value committed to this repository (e.g. the placeholder"
                f" from .env.example), so anyone can forge tokens with it; {KEYGEN_HINT}"
            ]
        return []

    def _production_problems(self) -> list[str]:
        """Settings that are only safe for development."""
        if self.environment != Environment.PRODUCTION:
            return []
        if not self.cors_origins:
            return [
                "CORS_ORIGINS must be set to the comma-separated origins allowed to call the API"
            ]
        return [
            f"CORS_ORIGINS entry {problem}"
            for origin in self.cors_origins
            if (problem := cors_origin_problem(origin)) is not None
        ]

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
