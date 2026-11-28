"""Project and workspace file Pydantic schemas."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class CreateProjectRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)


class UpdateProjectRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)


class ProjectResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    user_id: UUID
    name: str
    description: str | None = None
    workspace_id: str
    created_at: datetime


class FileEntry(BaseModel):
    path: str
    name: str
    type: Literal["file", "directory"]
    size_bytes: int | None = None


class FileContentResponse(BaseModel):
    project_id: UUID
    path: str
    content: str
    size_bytes: int
    encoding: str = "utf-8"
