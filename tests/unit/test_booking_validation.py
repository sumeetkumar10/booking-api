from datetime import UTC, datetime, timedelta

import pytest

from app.core.config import Settings
from app.core.exceptions import BusinessRuleError
from app.services.booking import validate_booking_window

NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)


def check(settings: Settings, start: datetime, minutes: int) -> None:
    validate_booking_window(start, start + timedelta(minutes=minutes), now=NOW, settings=settings)


def test_valid_window_passes(settings: Settings) -> None:
    check(settings, NOW + timedelta(hours=1), 60)


@pytest.mark.parametrize(
    ("start_offset", "minutes", "code"),
    [
        (timedelta(hours=-1), 60, "booking_in_past"),
        (timedelta(0), 60, "booking_in_past"),
        (timedelta(days=91), 60, "booking_too_far_ahead"),
        (timedelta(hours=1), 14, "booking_too_short"),
        (timedelta(hours=1), 481, "booking_too_long"),
        (timedelta(hours=1), 0, "invalid_time_range"),
        (timedelta(hours=1), -30, "invalid_time_range"),
    ],
)
def test_rule_violations(
    settings: Settings, start_offset: timedelta, minutes: int, code: str
) -> None:
    with pytest.raises(BusinessRuleError) as exc:
        check(settings, NOW + start_offset, minutes)
    assert exc.value.code == code


@pytest.mark.parametrize("minutes", [15, 480])
def test_duration_bounds_are_inclusive(settings: Settings, minutes: int) -> None:
    check(settings, NOW + timedelta(hours=1), minutes)


def test_max_days_ahead_is_inclusive(settings: Settings) -> None:
    check(settings, NOW + timedelta(days=90), 60)
