import re
import secrets
import shutil
import subprocess
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.core.config import (
    KNOWN_PUBLIC_JWT_SECRETS,
    PLACEHOLDER_JWT_SECRET,
    Environment,
    InsecureSettingsError,
    Settings,
    _canonical_host,
    cors_origin_problem,
)
from app.main import create_app
from tests.conftest import TEST_JWT_SECRET

# Generated per run: every secret committed to the repo is refused outside ENVIRONMENT=test.
REAL_SECRET = secrets.token_urlsafe(48)
CI_SECRET = "ci-only-secret-key-that-is-long-enough-1234567890"
DATABASE_URL = "postgresql+asyncpg://booking:db-password-123@db:5432/booking"
ROOT = Path(__file__).resolve().parents[2]
ENV_EXAMPLE = ROOT / ".env.example"
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"


def build(**values: object) -> Settings:
    """Settings from these values and the process environment only (never .env)."""
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def make_settings(environment: Environment, **overrides: object) -> Settings:
    """Valid settings for the environment, with the given values changed."""
    values: dict[str, object] = {"environment": environment, "jwt_secret_key": REAL_SECRET}
    if environment == Environment.PRODUCTION:
        values["cors_origins"] = "https://app.example.com"
    return build(**(values | overrides))


# --- known public secrets ---------------------------------------------------------------


def test_env_example_uses_the_placeholder() -> None:
    # Keeps the refused value in step with the file people copy to .env.
    lines = ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()
    assert f"JWT_SECRET_KEY={PLACEHOLDER_JWT_SECRET}" in lines
    assert PLACEHOLDER_JWT_SECRET in KNOWN_PUBLIC_JWT_SECRETS


# A JWT secret written into a committed file: an env-style assignment (.env files, YAML,
# shell) or, in Python, a string literal assigned to a *SECRET* name or jwt_secret_key, or
# wrapped in SecretStr(). Shorter values are refused by the length check anyway.
COMMITTED_SECRET_PATTERNS = [
    re.compile(r"JWT_SECRET_KEY\s*[=:]\s*[\"']?([^\s\"'#]{32,})"),
    re.compile(r"\b(?:\w*SECRET\w*|jwt_secret_key)\s*=\s*[\"']([^\"'\s]{32,})[\"']"),
    re.compile(r"SecretStr\(\s*[\"']([^\"'\s]{32,})[\"']"),
]


def tracked_files() -> list[Path]:
    git = shutil.which("git")
    if git is None or not (ROOT / ".git").exists():
        pytest.skip("needs a git checkout to list the committed files")
    result = subprocess.run(  # noqa: S603
        [git, "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
    )
    return [ROOT / name for name in result.stdout.decode().split("\0") if name]


def committed_secrets() -> dict[str, set[str]]:
    """Each JWT secret found in a tracked file, with the files it appears in."""
    found: dict[str, set[str]] = {}
    for path in tracked_files():
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        for pattern in COMMITTED_SECRET_PATTERNS:
            for secret in pattern.findall(text):
                found.setdefault(secret, set()).add(str(path.relative_to(ROOT)))
    return found


def test_every_committed_secret_is_known() -> None:
    # A secret committed anywhere (CI, .env.example, compose, tests) is public, so it must
    # be refused outside tests: add it to KNOWN_PUBLIC_JWT_SECRETS.
    found = committed_secrets()
    unknown = {
        secret: files for secret, files in found.items() if secret not in KNOWN_PUBLIC_JWT_SECRETS
    }
    assert not unknown, f"committed JWT secrets missing from KNOWN_PUBLIC_JWT_SECRETS: {unknown}"
    # The scan must keep finding the known locations, or it has stopped working.
    assert {PLACEHOLDER_JWT_SECRET, CI_SECRET, TEST_JWT_SECRET} <= found.keys()


def test_test_fixture_secret_is_known() -> None:
    # tests/conftest.py signs every test token with this; it is public like the others.
    assert TEST_JWT_SECRET in KNOWN_PUBLIC_JWT_SECRETS


def test_ci_runs_with_environment_test() -> None:
    # Otherwise any settings loaded in CI (migrations, CLI) would refuse the CI secret.
    assert re.search(r"^\s*ENVIRONMENT:\s*test\s*$", CI_WORKFLOW.read_text(encoding="utf-8"), re.M)


@pytest.mark.parametrize("environment", [Environment.LOCAL, Environment.PRODUCTION])
@pytest.mark.parametrize("secret", sorted(KNOWN_PUBLIC_JWT_SECRETS))
def test_known_public_secrets_are_refused_outside_tests(
    environment: Environment, secret: str
) -> None:
    with pytest.raises(InsecureSettingsError, match="committed to this repository"):
        make_settings(environment, jwt_secret_key=secret)


@pytest.mark.parametrize("secret", sorted(KNOWN_PUBLIC_JWT_SECRETS))
def test_known_public_secrets_are_allowed_in_tests(secret: str) -> None:
    settings = make_settings(Environment.TEST, jwt_secret_key=secret)
    assert settings.jwt_secret_key.get_secret_value() == secret


@pytest.mark.parametrize(
    "secret",
    [
        f'"{PLACEHOLDER_JWT_SECRET}"',
        f"'{PLACEHOLDER_JWT_SECRET}'",
        f"  {PLACEHOLDER_JWT_SECRET}\t",
        f'" {CI_SECRET} "',
    ],
)
def test_quoted_or_padded_known_secret_is_refused(secret: str) -> None:
    with pytest.raises(InsecureSettingsError, match="committed to this repository"):
        make_settings(Environment.PRODUCTION, jwt_secret_key=secret)


def test_refused_from_environment_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "local")
    monkeypatch.setenv("JWT_SECRET_KEY", PLACEHOLDER_JWT_SECRET)
    with pytest.raises(InsecureSettingsError, match="committed to this repository"):
        build()


def test_signing_key_is_kept_as_configured() -> None:
    # Normalization is only for the checks; the key itself must not change.
    secret = f'"{REAL_SECRET}"'
    settings = make_settings(Environment.PRODUCTION, jwt_secret_key=secret)
    assert settings.jwt_secret_key.get_secret_value() == secret


@pytest.mark.parametrize("environment", list(Environment))
@pytest.mark.parametrize("secret", ["too-short-secret", f'"{"x" * 30}"', " " * 40])
def test_short_secret_is_refused_everywhere(environment: Environment, secret: str) -> None:
    with pytest.raises(InsecureSettingsError, match="at least 32 characters"):
        make_settings(environment, jwt_secret_key=secret)


# --- production CORS --------------------------------------------------------------------


def test_production_accepts_real_settings() -> None:
    settings = make_settings(
        Environment.PRODUCTION, cors_origins="https://a.example.com, https://b.example.com"
    )
    assert settings.cors_origins == ["https://a.example.com", "https://b.example.com"]
    assert settings.docs_enabled is False


@pytest.mark.parametrize("cors_origins", [None, "", " , "])
def test_production_requires_cors_origins(
    monkeypatch: pytest.MonkeyPatch, cors_origins: str | None
) -> None:
    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    values = {} if cors_origins is None else {"cors_origins": cors_origins}
    with pytest.raises(InsecureSettingsError, match="CORS_ORIGINS must be set"):
        build(environment=Environment.PRODUCTION, jwt_secret_key=REAL_SECRET, **values)


@pytest.mark.parametrize(
    "origin",
    [
        "https://app.example.com",
        "http://localhost:3000",
        "https://app.example.com:8443",
        "http://127.0.0.1:8000",
        "http://[::1]:3000",
        "http://[2001:db8::1]",
        "https://xn--bcher-kva.example",
        "https://a_b.example.com",
        "http://localhost",
    ],
)
def test_valid_cors_origins(origin: str) -> None:
    assert cors_origin_problem(origin) is None


@pytest.mark.parametrize(
    ("origin", "reason"),
    [
        ("*", "'\\*' is not allowed"),
        ("null", "'null' is not allowed"),
        ("NULL", "'null' is not allowed"),
        ("https://*.example.com", "contains '\\*'"),
        ("https://app.example.com/", "must not have a path"),
        ("https://app.example.com/app", "must not have a path"),
        ("https://app.example.com?x=1", "must not have a path"),
        ("https://app.example.com?", "must not have a path"),
        ("https://app.example.com#top", "must not have a path"),
        ("app.example.com", "must be scheme://host"),
        ("ftp://app.example.com", "must be scheme://host"),
        ("https://", "must be scheme://host"),
        ("https://user:pw@app.example.com", "must not contain credentials"),
        ("https://app.example.com:abc", "not a valid origin"),
        ("https://app.example.com:99999", "not a valid origin"),
        ("https://app.example.com:0", "invalid port"),
        ("https://App.Example.com", "must be lowercase"),
        ("https://app.example.com:443", "default port 443"),
        ("http://app.example.com:80", "default port 80"),
        ("https://app.example.com:0443", "default port 443"),
        # Accepted before but never sent by a browser in this form.
        ("https://app.example.com:", "use 'https://app.example.com'"),
        ("https://app.example.com:080", "use 'https://app.example.com:80'"),
        ("http://[0:0::1]:3000", "use 'http://\\[::1\\]:3000'"),
        ("https://app example.com", "valid host name"),
        ("https://bücher.example", "punycode"),
        ("https://app.example.com;x", "valid host name"),
        ("https://app.example.com\\x", "valid host name"),
        ("https://app.example.com.", "valid host name"),
        ("https://app..example.com", "valid host name"),
        ("http://0x7f.0.0.1", "valid host name"),
        ("http://127.0.0.01", "valid host name"),
        ("https://1.2.3", "valid host name"),
        ("http://[::1%eth0]", "valid host name"),
        ("http://[::g]", "not a valid origin|valid host name"),
    ],
)
def test_production_refuses_bad_cors_origin(origin: str, reason: str) -> None:
    with pytest.raises(InsecureSettingsError, match=reason):
        make_settings(Environment.PRODUCTION, cors_origins=f"https://ok.example.com,{origin}")


@pytest.mark.parametrize(
    ("host", "canonical"),
    [
        ("::g", None),
        ("fe80::1%eth0", None),
        ("0:0::1", "[::1]"),
        ("app.example.com", "app.example.com"),
    ],
)
def test_canonical_host(host: str, canonical: str | None) -> None:
    # Hosts as urlsplit returns them; malformed IPv6 is normally rejected by urlsplit first.
    assert _canonical_host(host) == canonical


@pytest.mark.parametrize("environment", [Environment.LOCAL, Environment.TEST])
def test_cors_origins_are_not_checked_outside_production(environment: Environment) -> None:
    settings = make_settings(environment, cors_origins="*,null,https://a.example.com/")
    assert settings.cors_origins == ["*", "null", "https://a.example.com/"]


# --- reporting --------------------------------------------------------------------------


def test_production_reports_every_problem_at_once() -> None:
    with pytest.raises(InsecureSettingsError) as exc_info:
        make_settings(
            Environment.PRODUCTION,
            jwt_secret_key=PLACEHOLDER_JWT_SECRET,
            cors_origins="null,https://*.example.com",
        )
    message = str(exc_info.value)
    assert "JWT_SECRET_KEY" in message
    assert "'null'" in message
    assert "https://*.example.com" in message


def test_short_secret_does_not_hide_other_problems() -> None:
    with pytest.raises(InsecureSettingsError) as exc_info:
        make_settings(
            Environment.PRODUCTION, jwt_secret_key="short", cors_origins="https://a.com,*"
        )
    message = str(exc_info.value)
    assert "at least 32 characters" in message
    assert "'*' is not allowed" in message


@pytest.mark.parametrize("secret", [REAL_SECRET, "too-short-secret", PLACEHOLDER_JWT_SECRET])
def test_errors_never_include_secret_or_database_url(secret: str) -> None:
    with pytest.raises(InsecureSettingsError) as exc_info:
        make_settings(
            Environment.PRODUCTION,
            jwt_secret_key=secret,
            cors_origins="",
            database_url=DATABASE_URL,
        )
    message = str(exc_info.value)
    assert secret not in message
    assert "db-password-123" not in message


@pytest.mark.parametrize(
    ("values", "bad_value"),
    [
        # Missing field: pydantic would otherwise print the whole input dict.
        ({"database_url": DATABASE_URL, "environment": "production"}, None),
        ({"jwt_secret_key": REAL_SECRET, "access_token_expire_minutes": "abc-123"}, "abc-123"),
        ({"jwt_secret_key": REAL_SECRET, "environment": "prod-xyz"}, "prod-xyz"),
        ({"jwt_secret_key": REAL_SECRET, "db_pool_size": "not-a-number"}, "not-a-number"),
    ],
)
def test_validation_errors_never_echo_input(
    monkeypatch: pytest.MonkeyPatch, values: dict[str, object], bad_value: str | None
) -> None:
    monkeypatch.delenv("JWT_SECRET_KEY", raising=False)
    values = {"database_url": DATABASE_URL} | values
    with pytest.raises(ValidationError) as exc_info:
        build(**values)
    message = str(exc_info.value)
    assert "input_value" not in message
    assert "db-password-123" not in message
    assert REAL_SECRET not in message
    if bad_value is not None:
        assert bad_value not in message


def test_validation_errors_from_environment_never_echo_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JWT_SECRET_KEY", raising=False)
    monkeypatch.setenv("DATABASE_URL", DATABASE_URL)
    monkeypatch.setenv("ACCESS_TOKEN_EXPIRE_MINUTES", "abc-123")
    with pytest.raises(ValidationError) as exc_info:
        build()
    message = str(exc_info.value)
    assert "input_value" not in message
    assert "db-password-123" not in message
    assert "abc-123" not in message


@pytest.mark.parametrize("environment", [Environment.LOCAL, Environment.TEST])
def test_other_environments_keep_development_defaults(environment: Environment) -> None:
    settings = make_settings(environment, cors_origins="")
    assert settings.cors_origins == []
    assert settings.docs_enabled is True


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
