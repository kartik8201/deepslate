"""Workspace File Management REST API routes."""

from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import get_current_user_id
from backend.api.routes.projects import _ensure_project_access
from backend.config import Settings, get_settings
from backend.database.database import get_db
from backend.schemas.common import ApiErrorResponse, ApiSuccessResponse
from backend.schemas.project import FileContentResponse, FileEntry
from backend.services import file_service, project_service

router = APIRouter(prefix="/projects/{project_id}/files", tags=["files"])


class ProjectFilesData(BaseModel):
    """Project file listing payload per API_CONTRACTS.md Section 5.5."""

    project_id: UUID
    root_path: str
    entries: list[FileEntry]


@router.get(
    "",
    response_model=ApiSuccessResponse[ProjectFilesData],
    responses={
        400: {"model": ApiErrorResponse},
        401: {"model": ApiErrorResponse},
        403: {"model": ApiErrorResponse},
        404: {"model": ApiErrorResponse},
    },
    status_code=status.HTTP_200_OK,
    summary="List project workspace files",
)
async def list_project_files_endpoint(
    project_id: str,
    path: str = Query(
        default="",
        description="Optional POSIX-relative directory path within the workspace.",
    ),
    db: AsyncSession = Depends(get_db),
    current_user_id: str = Depends(get_current_user_id),
    settings: Settings = Depends(get_settings),
) -> ApiSuccessResponse[ProjectFilesData]:
    """List files inside an owned project's workspace, excluding .deepslate/."""
    project = await project_service.get_project_by_id(db, project_id)
    owned = _ensure_project_access(project, project_id, current_user_id)

    root_path, entries = file_service.list_workspace_files(
        settings.workspaces_dir,
        owned.workspace_id,
        subpath=path,
    )
    return ApiSuccessResponse(
        data=ProjectFilesData(
            project_id=UUID(owned.id),
            root_path=root_path,
            entries=entries,
        ),
        message="Project files listed",
    )


@router.get(
    "/content",
    response_model=ApiSuccessResponse[FileContentResponse],
    responses={
        400: {"model": ApiErrorResponse},
        401: {"model": ApiErrorResponse},
        403: {"model": ApiErrorResponse},
        404: {"model": ApiErrorResponse},
    },
    status_code=status.HTTP_200_OK,
    summary="Read a project workspace file",
)
async def get_project_file_content_endpoint(
    project_id: str,
    path: str = Query(
        ...,
        description="Required POSIX-relative file path within the workspace.",
    ),
    db: AsyncSession = Depends(get_db),
    current_user_id: str = Depends(get_current_user_id),
    settings: Settings = Depends(get_settings),
) -> ApiSuccessResponse[FileContentResponse]:
    """Read the UTF-8 contents of a single file inside an owned project's workspace."""
    project = await project_service.get_project_by_id(db, project_id)
    owned = _ensure_project_access(project, project_id, current_user_id)

    file_data = file_service.read_workspace_file(
        settings.workspaces_dir,
        owned.workspace_id,
        owned.id,
        file_path=path,
    )
    return ApiSuccessResponse(
        data=file_data,
        message="File content retrieved",
    )
