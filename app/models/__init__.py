"""Import every model here so Base.metadata is complete (Alembic autogenerate relies on it)."""

from app.models.booking import Booking, BookingStatus
from app.models.refresh_token import RefreshToken
from app.models.resource import Resource
from app.models.user import User, UserRole

__all__ = ["Booking", "BookingStatus", "RefreshToken", "Resource", "User", "UserRole"]
