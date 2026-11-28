from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ProjectCreate(BaseModel):
    """Request schema for creating a new project."""

    name: str = Field(
        ...,
        min_length=1,
        max_length=200,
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


class ProjectResponse(BaseModel):
    """Response schema representing a persisted project."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    description: str | None
    status: str
    created_at: datetime
    updated_at: datetime
