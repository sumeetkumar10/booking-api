"""Import every model here so Base.metadata is complete (Alembic autogenerate relies on it)."""

from app.models.refresh_token import RefreshToken
from app.models.resource import Resource
from app.models.user import User, UserRole

__all__ = ["RefreshToken", "Resource", "User", "UserRole"]
