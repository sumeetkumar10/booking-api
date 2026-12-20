import logging

import pytest

from app.core.config import Environment, Settings
from app.main import warn_if_proxy_not_trusted


def make_settings(environment: Environment, **overrides: object) -> Settings:
    if environment == Environment.PRODUCTION:
        overrides.setdefault("cors_origins", "https://app.example.com")  # required there
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment=environment,
        jwt_secret_key="unit-test-secret-key-that-is-long-enough",  # type: ignore[arg-type]
        **overrides,  # type: ignore[arg-type]
    )


def proxy_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "FORWARDED_ALLOW_IPS" in r.getMessage()]


def test_production_without_forwarded_allow_ips_warns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    with caplog.at_level(logging.WARNING, logger="app.main"):
        warn_if_proxy_not_trusted(make_settings(Environment.PRODUCTION))
    assert len(proxy_warnings(caplog)) == 1


@pytest.mark.parametrize(
    ("environment", "forwarded", "overrides"),
    [
        (Environment.PRODUCTION, "10.0.0.5", {}),
        (Environment.LOCAL, None, {}),
        (Environment.TEST, None, {}),
        (Environment.PRODUCTION, None, {"rate_limit_enabled": False}),
    ],
)
def test_no_warning_when_set_outside_production_or_without_rate_limits(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    environment: Environment,
    forwarded: str | None,
    overrides: dict[str, object],
) -> None:
    if forwarded is None:
        monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    else:
        monkeypatch.setenv("FORWARDED_ALLOW_IPS", forwarded)
    with caplog.at_level(logging.WARNING, logger="app.main"):
        warn_if_proxy_not_trusted(make_settings(environment, **overrides))
    assert proxy_warnings(caplog) == []
