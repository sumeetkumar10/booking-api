from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import (
    PLACEHOLDER_JWT_SECRET,
    Environment,
    InsecureSettingsError,
    Settings,
)
from app.main import create_app

REAL_SECRET = "unit-test-secret-key-that-is-long-enough"
ENV_EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"


def build(**values: object) -> Settings:
    """Settings from these values and the process environment only (never .env)."""
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def make_settings(environment: Environment, **overrides: object) -> Settings:
    """Valid settings for the environment, with the given values changed."""
    values: dict[str, object] = {"environment": environment, "jwt_secret_key": REAL_SECRET}
    if environment == Environment.PRODUCTION:
        values["cors_origins"] = "https://app.example.com"
    return build(**(values | overrides))


def test_env_example_uses_the_placeholder() -> None:
    # Keeps the refused value in step with the file people copy to .env.
    lines = ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()
    assert f"JWT_SECRET_KEY={PLACEHOLDER_JWT_SECRET}" in lines


def test_production_accepts_real_settings() -> None:
    settings = make_settings(
        Environment.PRODUCTION, cors_origins="https://a.example.com, https://b.example.com"
    )
    assert settings.cors_origins == ["https://a.example.com", "https://b.example.com"]
    assert settings.docs_enabled is False


def test_production_refuses_placeholder_secret() -> None:
    with pytest.raises(InsecureSettingsError, match="JWT_SECRET_KEY is still the placeholder"):
        make_settings(Environment.PRODUCTION, jwt_secret_key=PLACEHOLDER_JWT_SECRET)


@pytest.mark.parametrize("cors_origins", [None, "", " , "])
def test_production_requires_cors_origins(
    monkeypatch: pytest.MonkeyPatch, cors_origins: str | None
) -> None:
    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    values = {} if cors_origins is None else {"cors_origins": cors_origins}
    with pytest.raises(InsecureSettingsError, match="CORS_ORIGINS must be set"):
        build(environment=Environment.PRODUCTION, jwt_secret_key=REAL_SECRET, **values)


@pytest.mark.parametrize("cors_origins", ["*", "https://app.example.com,*"])
def test_production_refuses_wildcard_cors_origin(cors_origins: str) -> None:
    with pytest.raises(InsecureSettingsError, match="not '\\*'"):
        make_settings(Environment.PRODUCTION, cors_origins=cors_origins)


def test_production_reports_every_problem_at_once() -> None:
    with pytest.raises(InsecureSettingsError) as exc_info:
        make_settings(
            Environment.PRODUCTION, jwt_secret_key=PLACEHOLDER_JWT_SECRET, cors_origins=""
        )
    message = str(exc_info.value)
    assert "JWT_SECRET_KEY" in message
    assert "CORS_ORIGINS" in message


def test_production_reads_checks_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("JWT_SECRET_KEY", PLACEHOLDER_JWT_SECRET)
    monkeypatch.setenv("CORS_ORIGINS", "https://app.example.com")
    with pytest.raises(InsecureSettingsError, match="placeholder"):
        build()


@pytest.mark.parametrize("secret", [REAL_SECRET, "too-short-secret"])
def test_errors_never_include_secret_or_database_url(secret: str) -> None:
    database_url = "postgresql+asyncpg://booking:db-password-123@db:5432/booking"
    with pytest.raises(InsecureSettingsError) as exc_info:
        make_settings(
            Environment.PRODUCTION,
            jwt_secret_key=secret,
            cors_origins="",
            database_url=database_url,
        )
    message = str(exc_info.value)
    assert secret not in message
    assert "db-password-123" not in message


@pytest.mark.parametrize("environment", [Environment.LOCAL, Environment.TEST])
def test_other_environments_keep_development_defaults(environment: Environment) -> None:
    settings = make_settings(environment, jwt_secret_key=PLACEHOLDER_JWT_SECRET, cors_origins="")
    assert settings.cors_origins == []
    assert settings.docs_enabled is True


def test_short_secret_is_refused_everywhere() -> None:
    with pytest.raises(InsecureSettingsError, match="at least 32 characters"):
        make_settings(Environment.LOCAL, jwt_secret_key="too-short-secret")


DOC_PATHS = ["/docs", "/redoc", "/openapi.json"]


async def get_statuses(settings: Settings) -> dict[str, int]:
    app = create_app(settings)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            return {path: (await ac.get(path)).status_code for path in DOC_PATHS}
    finally:
        await app.state.engine.dispose()


async def test_production_hides_docs_and_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "127.0.0.1")  # silences the proxy warning
    statuses = await get_statuses(make_settings(Environment.PRODUCTION))
    assert statuses == dict.fromkeys(DOC_PATHS, 404)


@pytest.mark.parametrize("environment", [Environment.LOCAL, Environment.TEST])
async def test_docs_served_outside_production(environment: Environment) -> None:
    assert await get_statuses(make_settings(environment)) == dict.fromkeys(DOC_PATHS, 200)
