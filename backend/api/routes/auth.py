"""JWT Authentication REST API routes."""

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import get_current_user
from backend.config import Settings, get_settings
from backend.database.database import get_db
from backend.database.models import User
from backend.schemas.auth import (
    AuthTokenResponse,
    LoginRequest,
    RegisterRequest,
    UserResponse,
)
from backend.schemas.common import ApiSuccessResponse
from backend.services import auth_service

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/register",
    response_model=ApiSuccessResponse[AuthTokenResponse],
    status_code=status.HTTP_201_CREATED,
    summary="Register a new user account",
)
async def register_endpoint(
    payload: RegisterRequest,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> ApiSuccessResponse[AuthTokenResponse]:
    """Create a new user account and return a signed JWT access token."""
    result = await auth_service.register_user(db, payload, settings)
    return ApiSuccessResponse(data=result, message="User registered successfully")


@router.post(
    "/login",
    response_model=ApiSuccessResponse[AuthTokenResponse],
    status_code=status.HTTP_200_OK,
    summary="Authenticate and obtain a JWT access token",
)
async def login_endpoint(
    payload: LoginRequest,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> ApiSuccessResponse[AuthTokenResponse]:
    """Verify credentials and return a signed JWT access token."""
    result = await auth_service.login_user(db, payload.email, payload.password, settings)
    return ApiSuccessResponse(data=result, message="Login successful")


@router.get(
    "/me",
    response_model=ApiSuccessResponse[UserResponse],
    status_code=status.HTTP_200_OK,
    summary="Return the authenticated user's profile",
)
async def me_endpoint(
    current_user: User = Depends(get_current_user),
) -> ApiSuccessResponse[UserResponse]:
    """Return the profile of the currently authenticated user."""
    return ApiSuccessResponse(
        data=UserResponse.model_validate(current_user),
        message="Authenticated user retrieved",
    )
