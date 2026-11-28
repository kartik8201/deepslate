"""Shared FastAPI dependency functions for authentication and authorisation."""

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.errors import AppError
from backend.config import Settings, get_settings
from backend.database.database import get_db
from backend.database.models import User
from backend.services.auth_service import decode_access_token, get_user_by_id

_bearer_scheme = HTTPBearer(auto_error=False)


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> User:
    """Extract and validate a JWT Bearer token; return the authenticated User.

    Returns HTTP 401 for missing, expired, or invalid tokens.
    Returns HTTP 401 if the token's subject user no longer exists in the DB.
    """
    if credentials is None:
        raise AppError(
            status_code=401,
            code="UNAUTHORIZED",
            message="Authorization header with Bearer token is required",
        )

    claims = decode_access_token(credentials.credentials, settings)
    user_id: str | None = claims.get("sub")
    if not user_id:
        raise AppError(
            status_code=401,
            code="UNAUTHORIZED",
            message="Token subject claim is missing",
        )

    user = await get_user_by_id(db, user_id)
    if user is None:
        raise AppError(
            status_code=401,
            code="UNAUTHORIZED",
            message="Authenticated user no longer exists",
        )
    return user


async def get_current_user_id(
    current_user: User = Depends(get_current_user),
) -> str:
    """Return the string ID of the authenticated user.

    Convenience wrapper used by project and task routes.
    """
    return current_user.id
