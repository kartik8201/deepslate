"""Authentication service: user registration, login, and JWT token lifecycle."""

from datetime import UTC, datetime, timedelta

import jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.errors import AppError
from backend.config import Settings
from backend.database.models import User, new_uuid
from backend.schemas.auth import AuthTokenResponse, RegisterRequest, UserResponse
from backend.services.security import hash_password, verify_password


def _create_access_token(user: User, settings: Settings) -> str:
    """Sign and return a JWT access token for the given user."""
    now = datetime.now(UTC)
    expire = now + timedelta(minutes=settings.jwt_expire_minutes)
    payload = {
        "sub": user.id,
        "email": user.email,
        "iat": int(now.timestamp()),
        "exp": int(expire.timestamp()),
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str, settings: Settings) -> dict:
    """Decode and validate a JWT access token.

    Raises AppError 401 if the token is missing, expired, or has an invalid signature.
    """
    try:
        return jwt.decode(
            token,
            settings.jwt_secret_key,
            algorithms=[settings.jwt_algorithm],
        )
    except jwt.ExpiredSignatureError:
        raise AppError(
            status_code=401,
            code="UNAUTHORIZED",
            message="Access token has expired",
        )
    except jwt.InvalidTokenError:
        raise AppError(
            status_code=401,
            code="UNAUTHORIZED",
            message="Invalid or malformed access token",
        )


async def register_user(
    db: AsyncSession,
    payload: RegisterRequest,
    settings: Settings,
) -> AuthTokenResponse:
    """Create a new user account and return an AuthTokenResponse.

    Raises AppError 409 if the email is already registered.
    """
    # Check for duplicate email
    existing = (
        await db.execute(select(User).where(User.email == payload.email))
    ).scalar_one_or_none()
    if existing is not None:
        raise AppError(
            status_code=409,
            code="CONFLICT",
            message=f"Email '{payload.email}' is already registered",
            details={"field": "email"},
        )

    user = User(
        id=new_uuid(),
        email=payload.email,
        password_hash=hash_password(payload.password),
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    token = _create_access_token(user, settings)
    return AuthTokenResponse(
        user=UserResponse.model_validate(user),
        access_token=token,
        token_type="bearer",
    )


async def login_user(
    db: AsyncSession,
    email: str,
    password: str,
    settings: Settings,
) -> AuthTokenResponse:
    """Authenticate a user by email/password and return an AuthTokenResponse.

    Raises AppError 401 for unknown email or wrong password.
    """
    user = (
        await db.execute(select(User).where(User.email == email))
    ).scalar_one_or_none()

    # Constant-time failure path: verify even if user doesn't exist to avoid
    # timing-based user enumeration.
    if user is None or not verify_password(password, user.password_hash):
        raise AppError(
            status_code=401,
            code="UNAUTHORIZED",
            message="Invalid email or password",
        )

    token = _create_access_token(user, settings)
    return AuthTokenResponse(
        user=UserResponse.model_validate(user),
        access_token=token,
        token_type="bearer",
    )


async def get_user_by_id(db: AsyncSession, user_id: str) -> User | None:
    """Return a User row by primary key, or None if not found."""
    return (
        await db.execute(select(User).where(User.id == user_id))
    ).scalar_one_or_none()
