import asyncio
import uuid
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import Clock, utcnow
from app.core.config import Settings
from app.core.exceptions import AuthenticationError, PermissionDeniedError
from app.core.security import (
    create_access_token,
    dummy_password_hash,
    generate_refresh_token,
    hash_refresh_token,
    verify_password,
)
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.repositories.refresh_token import RefreshTokenRepository
from app.repositories.user import UserRepository
from app.schemas.auth import TokenPair


class AuthService:
    def __init__(self, session: AsyncSession, settings: Settings, *, clock: Clock = utcnow) -> None:
        self.session = session
        self.settings = settings
        self.users = UserRepository(session)
        self.refresh_tokens = RefreshTokenRepository(session)
        self._now = clock

    async def login(self, email: str, password: str) -> TokenPair:
        user = await self.users.get_by_email(email)
        # Always run one hash verification so response time doesn't reveal unknown emails.
        hashed = user.hashed_password if user else dummy_password_hash()
        password_ok = await asyncio.to_thread(verify_password, password, hashed)
        if user is None or not password_ok:
            raise AuthenticationError("Invalid credentials", code="invalid_credentials")
        if not user.is_active:
            raise PermissionDeniedError("Account is disabled", code="inactive_user")

        tokens = await self._issue_tokens(user, family_id=uuid.uuid4())
        await self.session.commit()
        return tokens

    async def refresh(self, raw_token: str) -> TokenPair:
        now = self._now()
        token = await self.refresh_tokens.get_by_hash_for_update(hash_refresh_token(raw_token))
        if token is None:
            raise AuthenticationError("Invalid refresh token", code="invalid_refresh_token")

        if token.revoked_at is not None:
            # A rotated-out token came back: assume theft and kill the whole session chain.
            await self.refresh_tokens.revoke_family(token.family_id, now=now)
            await self.session.commit()
            raise AuthenticationError("Refresh token reuse detected", code="refresh_token_reused")

        if token.expires_at <= now:
            raise AuthenticationError("Refresh token has expired", code="refresh_token_expired")

        user = await self.users.get(token.user_id)
        if user is None or not user.is_active:
            raise AuthenticationError("Invalid refresh token", code="invalid_refresh_token")

        token.revoked_at = now
        tokens = await self._issue_tokens(user, family_id=token.family_id)
        await self.session.commit()
        return tokens

    async def logout(self, raw_token: str) -> None:
        token = await self.refresh_tokens.get_by_hash_for_update(hash_refresh_token(raw_token))
        if token is not None and token.revoked_at is None:
            token.revoked_at = self._now()
            await self.session.commit()

    async def _issue_tokens(self, user: User, *, family_id: uuid.UUID) -> TokenPair:
        now = self._now()
        raw_refresh = generate_refresh_token()
        await self.refresh_tokens.add(
            RefreshToken(
                user_id=user.id,
                family_id=family_id,
                token_hash=hash_refresh_token(raw_refresh),
                expires_at=now + timedelta(days=self.settings.refresh_token_expire_days),
            )
        )
        access = create_access_token(
            user_id=user.id, role=user.role.value, settings=self.settings, now=now
        )
        return TokenPair(
            access_token=access,
            refresh_token=raw_refresh,
            expires_in=self.settings.access_token_expire_minutes * 60,
        )
