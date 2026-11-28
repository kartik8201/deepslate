"""Project Management REST API routes."""

from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.errors import AppError
from backend.config import Settings, get_settings
from backend.database.database import get_db
from backend.database.models import User
from backend.schemas.common import ApiErrorResponse, ApiSuccessResponse
from backend.schemas.project import (
    CreateProjectRequest,
    ProjectResponse,
    UpdateProjectRequest,
)
from backend.services import project_service

DEFAULT_DEV_USER_ID = "00000000-0000-4000-8000-000000000001"
DEFAULT_DEV_USER_EMAIL = "dev@deepslate.local"

router = APIRouter(prefix="/projects", tags=["projects"])


class PaginatedProjectsData(BaseModel):
    """Paginated project list payload per API_CONTRACTS.md Section 5.3."""

    items: list[ProjectResponse]
    total: int
    limit: int
    offset: int


class DeletedProjectData(BaseModel):
    """Project deletion payload per API_CONTRACTS.md Section 5.3."""

    deleted_project_id: UUID


async def get_current_user_id(db: AsyncSession = Depends(get_db)) -> str:
    """Resolve current authenticated user ID.

    Temporary Phase 1 integration stub until /api/v1/auth JWT dependency is
    wired in: ensures a default user row exists so SQLite foreign key
    constraints on projects.user_id are satisfied.
    """
    stmt = select(User.id).where(User.id == DEFAULT_DEV_USER_ID)
    existing_id = (await db.execute(stmt)).scalar_one_or_none()
    if existing_id is None:
        db.add(
            User(
                id=DEFAULT_DEV_USER_ID,
                email=DEFAULT_DEV_USER_EMAIL,
                password_hash="!integration-placeholder-hash",
            )
        )
        await db.commit()
    return DEFAULT_DEV_USER_ID


def _validate_non_blank_name(name: str) -> None:
    if not name.strip():
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="Request validation failed",
            details=[
                {
                    "field": "name",
                    "message": "Project name must not be empty or whitespace only",
                }
            ],
        )


def _ensure_project_access(project: object | None, project_id: str, user_id: str):
    if project is None:
        raise AppError(
            status_code=404,
            code="NOT_FOUND",
            message=f"Project with id '{project_id}' was not found",
            details={"resource": "project", "id": project_id},
        )
    if project.user_id != user_id:  # type: ignore[attr-defined]
        raise AppError(
            status_code=403,
            code="FORBIDDEN",
            message="You do not have permission to access this project",
            details={"resource": "project", "id": project_id},
        )
    return project


@router.post(
    "",
    response_model=ApiSuccessResponse[ProjectResponse],
    status_code=status.HTTP_201_CREATED,
    summary="Create a new project",
)
async def create_project_endpoint(
    payload: CreateProjectRequest,
    db: AsyncSession = Depends(get_db),
    current_user_id: str = Depends(get_current_user_id),
    settings: Settings = Depends(get_settings),
) -> ApiSuccessResponse[ProjectResponse]:
    """Create and persist a new project and provision its workspace."""
    _validate_non_blank_name(payload.name)
    project = await project_service.create_project(
        db,
        payload,
        user_id=current_user_id,
        workspaces_dir=settings.workspaces_dir,
    )
    return ApiSuccessResponse(
        data=ProjectResponse.model_validate(project),
        message="Project created",
    )


@router.get(
    "",
    response_model=ApiSuccessResponse[PaginatedProjectsData],
    status_code=status.HTTP_200_OK,
    summary="List projects",
)
async def list_projects_endpoint(
    limit: int = Query(
        default=20,
        ge=1,
        le=100,
        description="Maximum number of projects to return.",
    ),
    offset: int = Query(
        default=0,
        ge=0,
        description="Number of projects to skip.",
    ),
    db: AsyncSession = Depends(get_db),
    current_user_id: str = Depends(get_current_user_id),
) -> ApiSuccessResponse[PaginatedProjectsData]:
    """Retrieve a paginated list of persisted projects owned by the user."""
    projects, total = await project_service.list_projects(
        db, user_id=current_user_id, offset=offset, limit=limit
    )
    return ApiSuccessResponse(
        data=PaginatedProjectsData(
            items=[ProjectResponse.model_validate(p) for p in projects],
            total=total,
            limit=limit,
            offset=offset,
        ),
        message="Projects retrieved",
    )


@router.get(
    "/{project_id}",
    response_model=ApiSuccessResponse[ProjectResponse],
    responses={403: {"model": ApiErrorResponse}, 404: {"model": ApiErrorResponse}},
    status_code=status.HTTP_200_OK,
    summary="Get project details",
)
async def get_project_endpoint(
    project_id: str,
    db: AsyncSession = Depends(get_db),
    current_user_id: str = Depends(get_current_user_id),
) -> ApiSuccessResponse[ProjectResponse]:
    """Retrieve details for a single project by ID."""
    project = await project_service.get_project_by_id(db, project_id)
    owned = _ensure_project_access(project, project_id, current_user_id)
    return ApiSuccessResponse(
        data=ProjectResponse.model_validate(owned),
        message="Project retrieved",
    )


@router.patch(
    "/{project_id}",
    response_model=ApiSuccessResponse[ProjectResponse],
    responses={403: {"model": ApiErrorResponse}, 404: {"model": ApiErrorResponse}},
    status_code=status.HTTP_200_OK,
    summary="Update project details",
)
async def update_project_endpoint(
    project_id: str,
    payload: UpdateProjectRequest,
    db: AsyncSession = Depends(get_db),
    current_user_id: str = Depends(get_current_user_id),
) -> ApiSuccessResponse[ProjectResponse]:
    """Partially update an existing project's name or description."""
    if "name" in payload.model_fields_set:
        if payload.name is None:
            raise AppError(
                status_code=422,
                code="VALIDATION_ERROR",
                message="Request validation failed",
                details=[{"field": "name", "message": "Project name cannot be null"}],
            )
        _validate_non_blank_name(payload.name)

    project = await project_service.get_project_by_id(db, project_id)
    owned = _ensure_project_access(project, project_id, current_user_id)
    updated = await project_service.update_project(db, owned, payload)
    return ApiSuccessResponse(
        data=ProjectResponse.model_validate(updated),
        message="Project updated",
    )


@router.delete(
    "/{project_id}",
    response_model=ApiSuccessResponse[DeletedProjectData],
    responses={403: {"model": ApiErrorResponse}, 404: {"model": ApiErrorResponse}},
    status_code=status.HTTP_200_OK,
    summary="Delete a project and its workspace",
)
async def delete_project_endpoint(
    project_id: str,
    db: AsyncSession = Depends(get_db),
    current_user_id: str = Depends(get_current_user_id),
    settings: Settings = Depends(get_settings),
) -> ApiSuccessResponse[DeletedProjectData]:
    """Delete a project, its cascaded DB records, and its workspace directory."""
    project = await project_service.get_project_by_id(db, project_id)
    owned = _ensure_project_access(project, project_id, current_user_id)
    deleted_id = await project_service.delete_project(
        db,
        owned,
        workspaces_dir=settings.workspaces_dir,
    )
    return ApiSuccessResponse(
        data=DeletedProjectData(deleted_project_id=UUID(deleted_id)),
        message="Project and workspace deleted",
    )
