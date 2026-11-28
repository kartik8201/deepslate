"""Project management service layer using canonical SQLAlchemy models."""

from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database.models import Project, new_uuid
from backend.schemas.project import CreateProjectRequest, UpdateProjectRequest


async def create_project(
    db: AsyncSession,
    payload: CreateProjectRequest,
    *,
    user_id: str,
    workspaces_dir: Path | None = None,
) -> Project:
    """Persist a new project record, provision its workspace dir, and return it."""
    cleaned_name = payload.name.strip()
    cleaned_desc = payload.description.strip() if payload.description else None
    if cleaned_desc == "":
        cleaned_desc = None

    workspace_id = new_uuid()
    if workspaces_dir is not None:
        (workspaces_dir / workspace_id).mkdir(parents=True, exist_ok=True)

    project = Project(
        user_id=user_id,
        name=cleaned_name,
        description=cleaned_desc,
        workspace_id=workspace_id,
    )
    db.add(project)
    await db.commit()
    await db.refresh(project)
    return project


async def list_projects(
    db: AsyncSession,
    *,
    user_id: str,
    offset: int = 0,
    limit: int = 20,
) -> tuple[list[Project], int]:
    """Return paginated projects owned by user_id (newest first) and total count."""
    count_stmt = (
        select(func.count())
        .select_from(Project)
        .where(Project.user_id == user_id)
    )
    total = int((await db.execute(count_stmt)).scalar_one())

    stmt = (
        select(Project)
        .where(Project.user_id == user_id)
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
    project: Project,
    payload: UpdateProjectRequest,
) -> Project:
    """Partially update an existing project, commit, and return the refreshed model."""
    updates = payload.model_dump(exclude_unset=True)
    if "name" in updates and updates["name"] is not None:
        updates["name"] = updates["name"].strip()
    if "description" in updates:
        desc = updates["description"]
        updates["description"] = desc.strip() if desc and desc.strip() else None

    for field_name, value in updates.items():
        setattr(project, field_name, value)

    await db.commit()
    await db.refresh(project)
    return project
