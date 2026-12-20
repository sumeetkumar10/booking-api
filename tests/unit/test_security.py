import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.core.exceptions import AuthenticationError
from app.core.security import (
    create_access_token,
    decode_access_token,
    generate_refresh_token,
    hash_password,
    hash_refresh_token,
    verify_password,
)


def test_password_hash_roundtrip() -> None:
    hashed = hash_password("s3cret-password")
    assert hashed != "s3cret-password"
    assert verify_password("s3cret-password", hashed)
    assert not verify_password("wrong-password", hashed)


def test_access_token_roundtrip(settings: Settings) -> None:
    user_id = uuid.uuid4()
    token = create_access_token(user_id=user_id, role="admin", settings=settings)
    payload = decode_access_token(token, settings)
    assert payload.user_id == user_id
    assert payload.role == "admin"
    assert payload.expires_at > datetime.now(UTC)


def test_expired_access_token_rejected(settings: Settings) -> None:
    issued = datetime.now(UTC) - timedelta(minutes=settings.access_token_expire_minutes + 1)
    token = create_access_token(user_id=uuid.uuid4(), role="user", settings=settings, now=issued)
    with pytest.raises(AuthenticationError) as exc:
        decode_access_token(token, settings)
    assert exc.value.code == "token_expired"


def test_token_signed_with_other_key_rejected(settings: Settings) -> None:
    other = settings.model_copy(update={"jwt_secret_key": SecretStr("x" * 40)})
    token = create_access_token(user_id=uuid.uuid4(), role="user", settings=other)
    with pytest.raises(AuthenticationError) as exc:
        decode_access_token(token, settings)
    assert exc.value.code == "invalid_token"


def _encode(settings: Settings, **claims: object) -> str:
    now = datetime.now(UTC)
    base: dict[str, object] = {"iat": now, "exp": now + timedelta(minutes=5)}
    base.update(claims)
    return jwt.encode(base, settings.jwt_secret_key.get_secret_value(), algorithm="HS256")


@pytest.mark.parametrize(
    "claims",
    [
        {"sub": str(uuid.uuid4()), "type": "refresh"},  # wrong token type
        {"sub": "not-a-uuid", "type": "access"},  # malformed subject
        {"type": "access"},  # missing subject
    ],
)
def test_malformed_tokens_rejected(settings: Settings, claims: dict[str, object]) -> None:
    with pytest.raises(AuthenticationError):
        decode_access_token(_encode(settings, **claims), settings)


def test_garbage_token_rejected(settings: Settings) -> None:
    with pytest.raises(AuthenticationError):
        decode_access_token("not.a.jwt", settings)


def test_refresh_tokens_are_random_and_hash_deterministically() -> None:
    a, b = generate_refresh_token(), generate_refresh_token()
    assert a != b
    assert len(a) >= 43
    assert hash_refresh_token(a) == hash_refresh_token(a)
    assert hash_refresh_token(a) != hash_refresh_token(b)
    assert len(hash_refresh_token(a)) == 64
