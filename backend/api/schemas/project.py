from datetime import datetime, timezone
from typing import Annotated, Any, Generic, Literal, TypeVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    field_validator,
)

T = TypeVar("T")


def _serialize_utc_datetime(value: datetime) -> str:
    """Serialize datetimes as ISO 8601 UTC strings ending in 'Z'."""
    utc_dt = (
        value.replace(tzinfo=timezone.utc)
        if value.tzinfo is None
        else value.astimezone(timezone.utc)
    )
    return utc_dt.isoformat().replace("+00:00", "Z")


UTCDatetime = Annotated[datetime, PlainSerializer(_serialize_utc_datetime, return_type=str)]


class ErrorDetail(BaseModel):
    """Standard API error detail payload."""

    code: str
    message: str
    details: Any | None = None


class ApiSuccessResponse(BaseModel, Generic[T]):
    """Standard API success envelope."""

    success: Literal[True] = True
    data: T
    message: str


class ApiErrorResponse(BaseModel):
    """Standard API error envelope."""

    success: Literal[False] = False
    error: ErrorDetail


class CreateProjectRequest(BaseModel):
    """Request schema for creating a new project."""

    name: str = Field(
        ...,
        min_length=1,
        max_length=120,
        description="Human-readable name of the project.",
    )
    description: str | None = Field(
        default=None,
        max_length=2000,
        description="Optional description of the project.",
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        """Strip whitespace and ensure project name is not blank."""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Project name must not be empty or whitespace only.")
        return cleaned

    @field_validator("description")
    @classmethod
    def validate_description(cls, value: str | None) -> str | None:
        """Strip whitespace from optional description and normalize blank strings to None."""
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class UpdateProjectRequest(BaseModel):
    """Request schema for partially updating an existing project."""

    name: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        description="Updated project name.",
    )
    description: str | None = Field(
        default=None,
        max_length=2000,
        description="Updated project description.",
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        """Reject null or blank names when name is explicitly provided."""
        if value is None:
            raise ValueError("Project name cannot be null.")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Project name must not be empty or whitespace only.")
        return cleaned

    @field_validator("description")
    @classmethod
    def validate_description(cls, value: str | None) -> str | None:
        """Strip whitespace from optional description and normalize blank strings to None."""
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class ProjectResponse(BaseModel):
    """Response schema representing a persisted project."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    description: str | None
    status: str
    created_at: UTCDatetime
    updated_at: UTCDatetime


class PaginatedProjectsData(BaseModel):
    """Paginated project listing payload matching API_CONTRACTS.md."""

    items: list[ProjectResponse]
    total: int
    limit: int
    offset: int


# Backwards-compatible alias for internal imports
ProjectCreate = CreateProjectRequest
