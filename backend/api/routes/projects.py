from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.schemas.project import (
    ApiErrorResponse,
    ApiSuccessResponse,
    CreateProjectRequest,
    ErrorDetail,
    PaginatedProjectsData,
    ProjectResponse,
    UpdateProjectRequest,
)
from backend.database.connection import get_db
from backend.services import project_service

router = APIRouter(prefix="/api/v1/projects", tags=["projects"])


def _not_found_response(project_id: str) -> JSONResponse:
    """Build a standard contract-compliant 404 error response."""
    body = ApiErrorResponse(
        error=ErrorDetail(
            code="NOT_FOUND",
            message=f"Project with id '{project_id}' was not found",
            details={"resource": "project", "id": project_id},
        )
    )
    return JSONResponse(
        status_code=status.HTTP_404_NOT_FOUND,
        content=body.model_dump(),
    )


@router.post(
    "",
    response_model=ApiSuccessResponse[ProjectResponse],
    status_code=status.HTTP_201_CREATED,
    summary="Create a new project",
)
async def create_project_endpoint(
    payload: CreateProjectRequest,
    db: AsyncSession = Depends(get_db),
) -> ApiSuccessResponse[ProjectResponse]:
    """Create and persist a new project."""
    project = await project_service.create_project(db, payload)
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
) -> ApiSuccessResponse[PaginatedProjectsData]:
    """Retrieve a paginated list of persisted projects."""
    projects, total = await project_service.list_projects(
        db, offset=offset, limit=limit
    )
    return ApiSuccessResponse(
        data=PaginatedProjectsData(
            items=[ProjectResponse.model_validate(project) for project in projects],
            total=total,
            limit=limit,
            offset=offset,
        ),
        message="Projects retrieved",
    )


@router.get(
    "/{project_id}",
    response_model=ApiSuccessResponse[ProjectResponse],
    responses={404: {"model": ApiErrorResponse}},
    status_code=status.HTTP_200_OK,
    summary="Get project details",
)
async def get_project_endpoint(
    project_id: str,
    db: AsyncSession = Depends(get_db),
) -> ApiSuccessResponse[ProjectResponse] | JSONResponse:
    """Retrieve details for a single project by ID."""
    project = await project_service.get_project_by_id(db, project_id)
    if project is None:
        return _not_found_response(project_id)
    return ApiSuccessResponse(
        data=ProjectResponse.model_validate(project),
        message="Project retrieved",
    )


@router.patch(
    "/{project_id}",
    response_model=ApiSuccessResponse[ProjectResponse],
    responses={404: {"model": ApiErrorResponse}},
    status_code=status.HTTP_200_OK,
    summary="Update project details",
)
async def update_project_endpoint(
    project_id: str,
    payload: UpdateProjectRequest,
    db: AsyncSession = Depends(get_db),
) -> ApiSuccessResponse[ProjectResponse] | JSONResponse:
    """Partially update an existing project's name or description."""
    project = await project_service.update_project(db, project_id, payload)
    if project is None:
        return _not_found_response(project_id)
    return ApiSuccessResponse(
        data=ProjectResponse.model_validate(project),
        message="Project updated",
    )
