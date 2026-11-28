from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.schemas.project import ProjectCreate, ProjectResponse
from backend.database.connection import get_db
from backend.services import project_service

router = APIRouter(prefix="/api/projects", tags=["projects"])


@router.post(
    "",
    response_model=ProjectResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new project",
)
async def create_project_endpoint(
    payload: ProjectCreate,
    db: AsyncSession = Depends(get_db),
) -> ProjectResponse:
    """Create and persist a new project."""
    project = await project_service.create_project(db, payload)
    return ProjectResponse.model_validate(project)


@router.get(
    "",
    response_model=list[ProjectResponse],
    status_code=status.HTTP_200_OK,
    summary="List projects",
)
async def list_projects_endpoint(
    skip: int = Query(default=0, ge=0, description="Number of projects to skip."),
    limit: int = Query(
        default=100,
        ge=1,
        le=500,
        description="Maximum number of projects to return.",
    ),
    db: AsyncSession = Depends(get_db),
) -> list[ProjectResponse]:
    """Retrieve a paginated list of persisted projects."""
    projects = await project_service.list_projects(db, skip=skip, limit=limit)
    return [ProjectResponse.model_validate(project) for project in projects]


@router.get(
    "/{project_id}",
    response_model=ProjectResponse,
    status_code=status.HTTP_200_OK,
    summary="Get project details",
)
async def get_project_endpoint(
    project_id: str,
    db: AsyncSession = Depends(get_db),
) -> ProjectResponse:
    """Retrieve details for a single project by ID."""
    project = await project_service.get_project_by_id(db, project_id)
    if project is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Project '{project_id}' not found.",
        )
    return ProjectResponse.model_validate(project)
