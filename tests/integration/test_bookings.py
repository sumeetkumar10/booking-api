import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import ConflictError
from app.models.booking import Booking, BookingStatus
from app.models.resource import Resource
from app.models.user import User
from app.repositories.booking import BookingRepository
from tests.factories import auth_headers, make_booking, make_resource, make_user, slot

URL = "/api/v1/bookings"


@pytest.fixture
async def resource(db_session: AsyncSession) -> Resource:
    return await make_resource(db_session, name="Room A")


@pytest.fixture
async def bob(db_session: AsyncSession) -> User:
    return await make_user(db_session, email="bob@example.com", full_name="Bob")


@pytest.fixture
async def bob_client(app: FastAPI, bob: User, settings: Settings) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers=auth_headers(bob, settings),
    ) as ac:
        yield ac


def payload(resource: Resource, start: datetime, end: datetime, **extra: object) -> dict:
    return {
        "resource_id": str(resource.id),
        "start_at": start.isoformat(),
        "end_at": end.isoformat(),
        **extra,
    }


# --- create ---------------------------------------------------------------------


async def test_create_booking(user_client: AsyncClient, user: User, resource: Resource) -> None:
    start, end = slot()
    response = await user_client.post(URL, json=payload(resource, start, end, notes="standup"))
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "confirmed"
    assert body["user_id"] == str(user.id)
    assert body["notes"] == "standup"
    assert datetime.fromisoformat(body["start_at"]) == start


async def test_times_are_normalised_to_utc(user_client: AsyncClient, resource: Resource) -> None:
    start, end = slot()
    ist = timezone(timedelta(hours=5, minutes=30))
    response = await user_client.post(
        URL, json=payload(resource, start.astimezone(ist), end.astimezone(ist))
    )
    assert response.status_code == 201
    returned = datetime.fromisoformat(response.json()["start_at"])
    assert returned.utcoffset() == timedelta(0)
    assert returned == start


async def test_naive_datetimes_rejected(user_client: AsyncClient, resource: Resource) -> None:
    start, end = slot()
    body = payload(resource, start.replace(tzinfo=None), end.replace(tzinfo=None))
    assert (await user_client.post(URL, json=body)).status_code == 422


async def test_end_before_start_rejected_by_schema(
    user_client: AsyncClient, resource: Resource
) -> None:
    start, end = slot()
    assert (await user_client.post(URL, json=payload(resource, end, start))).status_code == 422


@pytest.mark.parametrize(
    ("start_end", "code"),
    [
        (
            lambda: (
                datetime.now(UTC) - timedelta(hours=2),
                datetime.now(UTC) - timedelta(hours=1),
            ),
            "booking_in_past",
        ),
        (lambda: slot(day=120), "booking_too_far_ahead"),
        (lambda: slot(minutes=5), "booking_too_short"),
        (lambda: slot(hour=1, minutes=9 * 60), "booking_too_long"),
    ],
)
async def test_business_rules(
    user_client: AsyncClient,
    resource: Resource,
    start_end: Callable[[], tuple[datetime, datetime]],
    code: str,
) -> None:
    start, end = start_end()
    response = await user_client.post(URL, json=payload(resource, start, end))
    assert response.status_code == 422
    assert response.json()["code"] == code


async def test_unknown_resource(user_client: AsyncClient) -> None:
    start, end = slot()
    body = {
        "resource_id": str(uuid.uuid4()),
        "start_at": start.isoformat(),
        "end_at": end.isoformat(),
    }
    response = await user_client.post(URL, json=body)
    assert response.status_code == 404
    assert response.json()["code"] == "resource_not_found"


async def test_inactive_resource(user_client: AsyncClient, db_session: AsyncSession) -> None:
    resource = await make_resource(db_session, is_active=False)
    start, end = slot()
    response = await user_client.post(URL, json=payload(resource, start, end))
    assert response.status_code == 409
    assert response.json()["code"] == "resource_inactive"


async def test_requires_authentication(client: AsyncClient, resource: Resource) -> None:
    start, end = slot()
    assert (await client.post(URL, json=payload(resource, start, end))).status_code == 401


# --- overlap ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("hour", "minutes"),
    [
        (10, 60),  # identical
        (9, 90),  # overlaps the start
        (10.5, 60),  # overlaps the end
        (9, 180),  # contains
        (10.25, 15),  # contained
    ],
)
async def test_overlapping_booking_conflicts(
    user_client: AsyncClient,
    bob_client: AsyncClient,
    resource: Resource,
    hour: float,
    minutes: int,
) -> None:
    start, end = slot(hour=10, minutes=60)
    assert (await user_client.post(URL, json=payload(resource, start, end))).status_code == 201

    other_start = start + timedelta(hours=hour - 10)
    other_end = other_start + timedelta(minutes=minutes)
    response = await bob_client.post(URL, json=payload(resource, other_start, other_end))
    assert response.status_code == 409
    assert response.json()["code"] == "booking_conflict"


async def test_back_to_back_bookings_allowed(user_client: AsyncClient, resource: Resource) -> None:
    start, end = slot(hour=10)
    assert (await user_client.post(URL, json=payload(resource, start, end))).status_code == 201
    after = await user_client.post(URL, json=payload(resource, end, end + timedelta(hours=1)))
    before = await user_client.post(URL, json=payload(resource, start - timedelta(hours=1), start))
    assert after.status_code == before.status_code == 201


async def test_same_slot_on_other_resource_allowed(
    user_client: AsyncClient, resource: Resource, db_session: AsyncSession
) -> None:
    other = await make_resource(db_session, name="Room B")
    start, end = slot()
    assert (await user_client.post(URL, json=payload(resource, start, end))).status_code == 201
    assert (await user_client.post(URL, json=payload(other, start, end))).status_code == 201


async def test_cancelled_booking_frees_slot(
    user_client: AsyncClient, bob_client: AsyncClient, resource: Resource
) -> None:
    start, end = slot()
    first = (await user_client.post(URL, json=payload(resource, start, end))).json()
    assert (await user_client.post(f"{URL}/{first['id']}/cancel")).status_code == 200
    assert (await bob_client.post(URL, json=payload(resource, start, end))).status_code == 201


async def test_database_constraint_blocks_overlap_without_precheck(
    db_session: AsyncSession, user: User, resource: Resource
) -> None:
    """Bypass the service's pre-check: the EXCLUDE constraint must still reject the row."""
    start, end = slot()
    await make_booking(db_session, user=user, resource=resource, start_at=start, end_at=end)
    repo = BookingRepository(db_session)
    clash = Booking(
        user_id=user.id,
        resource_id=resource.id,
        start_at=start + timedelta(minutes=30),
        end_at=end + timedelta(minutes=30),
    )
    with pytest.raises(ConflictError) as exc:
        await repo.add(clash)
    assert exc.value.code == "booking_conflict"
    # The failed insert was isolated in a savepoint, so the session is still usable.
    existing = await repo.find_overlapping(resource.id, start, end)
    assert existing is not None
    assert existing.start_at == start


async def test_database_check_constraint_rejects_inverted_range(
    db_session: AsyncSession, user: User, resource: Resource
) -> None:
    start, end = slot()
    with pytest.raises(IntegrityError):
        await BookingRepository(db_session).add(
            Booking(user_id=user.id, resource_id=resource.id, start_at=end, end_at=start)
        )


# --- read / list ----------------------------------------------------------------


async def test_owner_and_admin_can_read_others_cannot(
    user_client: AsyncClient,
    bob_client: AsyncClient,
    admin_client: AsyncClient,
    resource: Resource,
) -> None:
    start, end = slot()
    booking = (await user_client.post(URL, json=payload(resource, start, end))).json()
    assert (await user_client.get(f"{URL}/{booking['id']}")).status_code == 200
    assert (await admin_client.get(f"{URL}/{booking['id']}")).status_code == 200
    hidden = await bob_client.get(f"{URL}/{booking['id']}")
    assert hidden.status_code == 404
    assert hidden.json()["code"] == "booking_not_found"


async def test_users_only_list_their_own_bookings(
    user_client: AsyncClient,
    db_session: AsyncSession,
    user: User,
    bob: User,
    resource: Resource,
) -> None:
    mine = await make_booking(db_session, user=user, resource=resource, **_kw(slot(hour=8)))
    await make_booking(db_session, user=bob, resource=resource, **_kw(slot(hour=12)))

    page = (await user_client.get(URL)).json()
    assert [b["id"] for b in page["items"]] == [str(mine.id)]

    # Asking for someone else's bookings is silently scoped to your own.
    sneaky = (await user_client.get(URL, params={"user_id": str(bob.id)})).json()
    assert [b["id"] for b in sneaky["items"]] == [str(mine.id)]


async def test_admin_lists_and_filters_all_bookings(
    admin_client: AsyncClient,
    db_session: AsyncSession,
    user: User,
    bob: User,
    resource: Resource,
) -> None:
    room_b = await make_resource(db_session, name="Room B")
    a = await make_booking(db_session, user=user, resource=resource, **_kw(slot(day=1, hour=9)))
    b = await make_booking(db_session, user=bob, resource=resource, **_kw(slot(day=2, hour=9)))
    c = await make_booking(
        db_session,
        user=bob,
        resource=room_b,
        status=BookingStatus.CANCELLED,
        **_kw(slot(day=3, hour=9)),
    )

    async def ids(**params: str) -> list[str]:
        response = await admin_client.get(URL, params=params)
        assert response.status_code == 200, response.text
        return [item["id"] for item in response.json()["items"]]

    assert await ids() == [str(a.id), str(b.id), str(c.id)]
    assert await ids(user_id=str(bob.id)) == [str(b.id), str(c.id)]
    assert await ids(resource_id=str(room_b.id)) == [str(c.id)]
    assert await ids(status="cancelled") == [str(c.id)]

    day2_start, _ = slot(day=2, hour=0, minutes=1)
    day3_start, _ = slot(day=3, hour=0, minutes=1)
    assert await ids(**{"from": day2_start.isoformat(), "to": day3_start.isoformat()}) == [
        str(b.id)
    ]

    page = (await admin_client.get(URL, params={"limit": 2, "offset": 2})).json()
    assert page["total"] == 3
    assert [i["id"] for i in page["items"]] == [str(c.id)]


def _kw(times: tuple[datetime, datetime]) -> dict[str, datetime]:
    return {"start_at": times[0], "end_at": times[1]}


# --- cancel ---------------------------------------------------------------------


async def test_cancel_own_booking(user_client: AsyncClient, resource: Resource) -> None:
    start, end = slot()
    booking = (await user_client.post(URL, json=payload(resource, start, end))).json()
    response = await user_client.post(f"{URL}/{booking['id']}/cancel")
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    assert response.json()["cancelled_at"] is not None

    again = await user_client.post(f"{URL}/{booking['id']}/cancel")
    assert again.status_code == 409
    assert again.json()["code"] == "booking_already_cancelled"


async def test_cannot_cancel_someone_elses_booking(
    user_client: AsyncClient, bob_client: AsyncClient, resource: Resource
) -> None:
    start, end = slot()
    booking = (await user_client.post(URL, json=payload(resource, start, end))).json()
    assert (await bob_client.post(f"{URL}/{booking['id']}/cancel")).status_code == 404
    assert (await bob_client.post(f"{URL}/{uuid.uuid4()}/cancel")).status_code == 404


async def test_started_booking_only_cancellable_by_admin(
    user_client: AsyncClient,
    admin_client: AsyncClient,
    db_session: AsyncSession,
    user: User,
    resource: Resource,
) -> None:
    now = datetime.now(UTC)
    booking = await make_booking(
        db_session,
        user=user,
        resource=resource,
        start_at=now - timedelta(minutes=10),
        end_at=now + timedelta(minutes=50),
    )
    denied = await user_client.post(f"{URL}/{booking.id}/cancel")
    assert denied.status_code == 409
    assert denied.json()["code"] == "booking_already_started"
    assert (await admin_client.post(f"{URL}/{booking.id}/cancel")).status_code == 200


# --- availability -------------------------------------------------------------


async def test_availability_lists_confirmed_busy_slots(
    user_client: AsyncClient, db_session: AsyncSession, user: User, resource: Resource
) -> None:
    other = await make_resource(db_session, name="Room B")
    b1 = await make_booking(db_session, user=user, resource=resource, **_kw(slot(hour=9)))
    b2 = await make_booking(db_session, user=user, resource=resource, **_kw(slot(hour=14)))
    await make_booking(
        db_session,
        user=user,
        resource=resource,
        status=BookingStatus.CANCELLED,
        **_kw(slot(hour=11)),
    )
    await make_booking(db_session, user=user, resource=other, **_kw(slot(hour=12)))
    await make_booking(db_session, user=user, resource=resource, **_kw(slot(day=2, hour=9)))

    day_start, _ = slot(hour=0)
    day_end = day_start + timedelta(days=1)
    response = await user_client.get(
        f"/api/v1/resources/{resource.id}/availability",
        params={"start": day_start.isoformat(), "end": day_end.isoformat()},
    )
    assert response.status_code == 200
    busy = response.json()["busy"]
    assert [datetime.fromisoformat(s["start_at"]) for s in busy] == [b1.start_at, b2.start_at]


@pytest.mark.parametrize(("days", "code"), [(0, "invalid_time_range"), (32, "window_too_large")])
async def test_availability_window_validation(
    user_client: AsyncClient, resource: Resource, days: int, code: str
) -> None:
    start, _ = slot()
    response = await user_client.get(
        f"/api/v1/resources/{resource.id}/availability",
        params={"start": start.isoformat(), "end": (start + timedelta(days=days)).isoformat()},
    )
    assert response.status_code == 422
    assert response.json()["code"] == code


async def test_availability_hidden_for_inactive_resource(
    user_client: AsyncClient, db_session: AsyncSession
) -> None:
    resource = await make_resource(db_session, is_active=False)
    start, end = slot()
    response = await user_client.get(
        f"/api/v1/resources/{resource.id}/availability",
        params={"start": start.isoformat(), "end": end.isoformat()},
    )
    assert response.status_code == 404
