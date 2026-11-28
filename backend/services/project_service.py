from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.schemas.project import CreateProjectRequest, UpdateProjectRequest
from backend.database.models import Project


async def create_project(
    db: AsyncSession, payload: CreateProjectRequest
) -> Project:
    """Persist a new project record and return the refreshed ORM instance."""
    project = Project(
        name=payload.name,
        description=payload.description,
    )
    db.add(project)
    await db.flush()
    await db.refresh(project)
    return project


async def list_projects(
    db: AsyncSession,
    *,
    offset: int = 0,
    limit: int = 20,
) -> tuple[list[Project], int]:
    """Return paginated projects ordered newest first along with total count."""
    count_stmt = select(func.count()).select_from(Project)
    total = int((await db.execute(count_stmt)).scalar_one())

    stmt = (
        select(Project)
        .order_by(Project.created_at.desc(), Project.id.desc())
        .offset(offset)
        .limit(limit)
    )
    result = await db.execute(stmt)
    return list(result.scalars().all()), total


async def get_project_by_id(db: AsyncSession, project_id: str) -> Project | None:
    """Return a single project by its unique ID, or None if not found."""
    stmt = select(Project).where(Project.id == project_id)
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def update_project(
    db: AsyncSession,
    project_id: str,
    payload: UpdateProjectRequest,
) -> Project | None:
    """Partially update an existing project and return it, or None if not found."""
    project = await get_project_by_id(db, project_id)
    if project is None:
        return None

    updates = payload.model_dump(exclude_unset=True)
    for field_name, value in updates.items():
        setattr(project, field_name, value)

    await db.flush()
    await db.refresh(project)
    return project
