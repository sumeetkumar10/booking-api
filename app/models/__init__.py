"""Import every model here so Base.metadata is complete (Alembic autogenerate relies on it)."""

from app.models.refresh_token import RefreshToken
from app.models.user import User, UserRole

__all__ = ["RefreshToken", "User", "UserRole"]
