import uuid
from datetime import UTC, datetime
from typing import Self

from pydantic import AwareDatetime, BaseModel, Field, field_validator, model_validator

from app.models.booking import BookingStatus
from app.schemas.common import ORMModel


class BookingCreate(BaseModel):
    resource_id: uuid.UUID
    start_at: AwareDatetime = Field(description="Timezone-aware; stored in UTC")
    end_at: AwareDatetime = Field(description="Timezone-aware, exclusive; stored in UTC")
    notes: str | None = Field(default=None, max_length=1000)

    @field_validator("start_at", "end_at")
    @classmethod
    def _to_utc(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def _end_after_start(self) -> Self:
        if self.end_at <= self.start_at:
            raise ValueError("end_at must be after start_at")
        return self


class BookingRead(ORMModel):
    id: uuid.UUID
    user_id: uuid.UUID
    resource_id: uuid.UUID
    start_at: datetime
    end_at: datetime
    status: BookingStatus
    notes: str | None
    cancelled_at: datetime | None
    created_at: datetime


class BusySlot(ORMModel):
    start_at: datetime
    end_at: datetime


class Availability(BaseModel):
    resource_id: uuid.UUID
    start: datetime
    end: datetime
    busy: list[BusySlot]
