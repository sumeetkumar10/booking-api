import asyncio
import hashlib
import uuid
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import Clock, utcnow
from app.core.config import Settings
from app.core.exceptions import AuthenticationError, PermissionDeniedError, RateLimitedError
from app.core.rate_limit import RateLimitStore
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

# Longest email the users table can hold (users.email is VARCHAR(320)); no account has more.
MAX_EMAIL_LENGTH = 320
LOGIN_ACCOUNT_SCOPE = "login:account"
LOGIN_ACCOUNT_IP_SCOPE = "login:account_ip"


def login_account_key(email: str) -> str:
    """Fixed-size rate-limit key for a login email, matched case-insensitively."""
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()


def login_account_ip_key(account_key: str, client_key: str) -> str:
    """Rate-limit key for login attempts on one account from one client network."""
    return f"{account_key}:{client_key}"


class AuthService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        *,
        clock: Clock = utcnow,
        rate_limiter: RateLimitStore | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        self.users = UserRepository(session)
        self.refresh_tokens = RefreshTokenRepository(session)
        self._now = clock
        self._rate_limiter = rate_limiter if settings.rate_limit_enabled else None

    async def login(self, email: str, password: str, *, client_key: str | None = None) -> TokenPair:
        """Exchange credentials for tokens.

        ``client_key`` identifies the caller's network for rate limiting (see
        ``app.core.rate_limit.client_key``); None when the client address is unknown.
        """
        if len(email) > MAX_EMAIL_LENGTH:
            # No account can match, so refuse before the limiter stores anything for it.
            raise AuthenticationError("Invalid credentials", code="invalid_credentials")

        account_key = login_account_key(email)
        account_ip_key = (
            login_account_ip_key(account_key, client_key) if client_key is not None else None
        )
        await self._count_login_attempt(account_key, account_ip_key)

        user = await self.users.get_by_email(email)
        # Always run one hash verification so response time doesn't reveal unknown emails.
        hashed = user.hashed_password if user else dummy_password_hash()
        password_ok = await asyncio.to_thread(verify_password, password, hashed)
        if user is None or not password_ok:
            raise AuthenticationError("Invalid credentials", code="invalid_credentials")

        if self._rate_limiter is not None and account_ip_key is not None:
            # Only this client's counter: resetting the account-wide cap would let the
            # owner's own logins refill the budget of someone guessing from elsewhere.
            await self._rate_limiter.reset(LOGIN_ACCOUNT_IP_SCOPE, account_ip_key)
        if not user.is_active:
            raise PermissionDeniedError("Account is disabled", code="inactive_user")

        tokens = await self._issue_tokens(user, family_id=uuid.uuid4())
        await self.session.commit()
        return tokens

    async def _count_login_attempt(self, account_key: str, account_ip_key: str | None) -> None:
        """Cap password guesses against one email.

        Two limits apply. The strict one counts attempts per (account, client network), so
        someone guessing from their own network cannot lock the owner out from theirs.
        The looser account-wide cap bounds guessing spread over many networks; reaching it
        takes many networks, since each one can add at most its strict limit.

        Every attempt is counted up front, atomically, before the costly hash check, so
        parallel requests cannot all slip in under the limit. A correct password resets
        the caller's (account, network) count, so in effect only consecutive failures add
        up there. Unknown emails are counted the same way, so a 429 does not reveal whether
        an account exists.
        """
        if self._rate_limiter is None:
            return
        if account_ip_key is not None:
            decision = await self._rate_limiter.hit(
                LOGIN_ACCOUNT_IP_SCOPE, account_ip_key, self.settings.login_account_ip_rate_limit
            )
            if not decision.allowed:
                # Stop here: refused attempts must not count against the account-wide cap,
                # or one network could fill it on its own and lock the owner out.
                raise self._too_many_attempts(decision.retry_after)
        decision = await self._rate_limiter.hit(
            LOGIN_ACCOUNT_SCOPE, account_key, self.settings.login_account_rate_limit
        )
        if not decision.allowed:
            raise self._too_many_attempts(decision.retry_after)

    @staticmethod
    def _too_many_attempts(retry_after: int) -> RateLimitedError:
        # The same response for both limits, so it does not tell which one was reached.
        return RateLimitedError(
            "Too many login attempts for this account, try again later",
            retry_after=retry_after,
        )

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
