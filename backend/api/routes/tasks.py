"""Task Management REST API routes."""

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import get_current_user_id
from backend.api.errors import AppError
from backend.api.routes.projects import _ensure_project_access
from backend.database.database import get_db
from backend.database.models import Task
from backend.schemas.common import ApiErrorResponse, ApiSuccessResponse, TaskStatus
from backend.schemas.task import CreateTaskRequest, TaskResponse
from backend.services import project_service, task_service

router = APIRouter(tags=["tasks"])


class PaginatedTasksData(BaseModel):
    """Paginated task list payload per API_CONTRACTS.md Section 5.4."""

    items: list[TaskResponse]
    total: int
    limit: int
    offset: int


class CancelTaskData(BaseModel):
    """Task cancellation payload per API_CONTRACTS.md Section 5.4."""

    task_id: UUID
    status: TaskStatus
    updated_at: datetime


class RetryTaskData(BaseModel):
    """Task retry payload per API_CONTRACTS.md Section 5.4."""

    task_id: UUID
    status: TaskStatus
    retry_count: int
    debug_cycle_count: int
    updated_at: datetime


class TaskEventEnvelope(BaseModel):
    """Single task event entry per API_CONTRACTS.md Section 5.4 events response."""

    event_id: str
    task_id: str
    sequence: int
    type: str
    timestamp: datetime
    data: Any


class TaskEventsData(BaseModel):
    """Task events list payload per API_CONTRACTS.md Section 5.4."""

    task_id: str
    events: list[TaskEventEnvelope]
    last_sequence: int


def _ensure_task_access(task: Task | None, task_id: str, user_id: str) -> Task:
    if task is None:
        raise AppError(
            status_code=404,
            code="NOT_FOUND",
            message=f"Task with id '{task_id}' was not found",
            details={"resource": "task", "id": task_id},
        )
    if task.project.user_id != user_id:
        raise AppError(
            status_code=403,
            code="FORBIDDEN",
            message="You do not have permission to access this task",
            details={"resource": "task", "id": task_id},
        )
    return task


@router.post(
    "/projects/{project_id}/tasks",
    response_model=ApiSuccessResponse[TaskResponse],
    responses={403: {"model": ApiErrorResponse}, 404: {"model": ApiErrorResponse}},
    status_code=status.HTTP_201_CREATED,
    summary="Create and queue a task for a project",
)
async def create_project_task_endpoint(
    project_id: str,
    payload: CreateTaskRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user_id: str = Depends(get_current_user_id),
) -> ApiSuccessResponse[TaskResponse]:
    """Create a persistent QUEUED task under an owned project."""
    project = await project_service.get_project_by_id(db, project_id)
    owned_project = _ensure_project_access(project, project_id, current_user_id)
    task = await task_service.create_task(db, owned_project, payload)
    await db.commit()
    await db.refresh(task)
    worker = getattr(request.app.state, "task_worker", None)
    if worker is not None:
        if hasattr(worker, "notify"):
            worker.notify()
        elif hasattr(worker, "enqueue"):
            worker.enqueue(task.id)
    return ApiSuccessResponse(
        data=TaskResponse.model_validate(task),
        message="Task created and queued",
    )


@router.get(
    "/projects/{project_id}/tasks",
    response_model=ApiSuccessResponse[PaginatedTasksData],
    responses={403: {"model": ApiErrorResponse}, 404: {"model": ApiErrorResponse}},
    status_code=status.HTTP_200_OK,
    summary="List tasks for a project",
)
async def list_project_tasks_endpoint(
    project_id: str,
    task_status: TaskStatus | None = Query(
        default=None,
        alias="status",
        description="Optional task status filter.",
    ),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    current_user_id: str = Depends(get_current_user_id),
) -> ApiSuccessResponse[PaginatedTasksData]:
    """List paginated tasks belonging to an owned project."""
    project = await project_service.get_project_by_id(db, project_id)
    _ensure_project_access(project, project_id, current_user_id)
    tasks, total = await task_service.list_tasks(
        db,
        user_id=current_user_id,
        project_id=project_id,
        status=task_status,
        offset=offset,
        limit=limit,
    )
    return ApiSuccessResponse(
        data=PaginatedTasksData(
            items=[TaskResponse.model_validate(t) for t in tasks],
            total=total,
            limit=limit,
            offset=offset,
        ),
        message="Project tasks retrieved",
    )


@router.get(
    "/tasks",
    response_model=ApiSuccessResponse[PaginatedTasksData],
    responses={403: {"model": ApiErrorResponse}, 404: {"model": ApiErrorResponse}},
    status_code=status.HTTP_200_OK,
    summary="List tasks with optional project and status filtering",
)
async def list_tasks_endpoint(
    project_id: str | None = Query(default=None, description="Filter by project ID."),
    task_status: TaskStatus | None = Query(
        default=None,
        alias="status",
        description="Filter by task status.",
    ),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    current_user_id: str = Depends(get_current_user_id),
) -> ApiSuccessResponse[PaginatedTasksData]:
    """List paginated tasks owned by the current user."""
    if project_id is not None:
        project = await project_service.get_project_by_id(db, project_id)
        _ensure_project_access(project, project_id, current_user_id)

    tasks, total = await task_service.list_tasks(
        db,
        user_id=current_user_id,
        project_id=project_id,
        status=task_status,
        offset=offset,
        limit=limit,
    )
    return ApiSuccessResponse(
        data=PaginatedTasksData(
            items=[TaskResponse.model_validate(t) for t in tasks],
            total=total,
            limit=limit,
            offset=offset,
        ),
        message="Tasks retrieved",
    )


@router.get(
    "/tasks/{task_id}",
    response_model=ApiSuccessResponse[TaskResponse],
    responses={403: {"model": ApiErrorResponse}, 404: {"model": ApiErrorResponse}},
    status_code=status.HTTP_200_OK,
    summary="Get task details",
)
async def get_task_endpoint(
    task_id: str,
    db: AsyncSession = Depends(get_db),
    current_user_id: str = Depends(get_current_user_id),
) -> ApiSuccessResponse[TaskResponse]:
    """Retrieve a single task by ID if owned by the current user."""
    task = await task_service.get_task_by_id(db, task_id)
    owned_task = _ensure_task_access(task, task_id, current_user_id)
    return ApiSuccessResponse(
        data=TaskResponse.model_validate(owned_task),
        message="Task retrieved",
    )


@router.post(
    "/tasks/{task_id}/cancel",
    response_model=ApiSuccessResponse[CancelTaskData],
    responses={
        403: {"model": ApiErrorResponse},
        404: {"model": ApiErrorResponse},
        409: {"model": ApiErrorResponse},
    },
    status_code=status.HTTP_200_OK,
    summary="Cancel a task",
)
async def cancel_task_endpoint(
    task_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user_id: str = Depends(get_current_user_id),
) -> ApiSuccessResponse[CancelTaskData]:
    """Request cancellation of an active or queued task."""
    task = await task_service.get_task_by_id(db, task_id)
    owned_task = _ensure_task_access(task, task_id, current_user_id)
    cancelled = await task_service.cancel_task(db, owned_task)
    coordinator = getattr(request.app.state, "runtime_coordinator", None)
    if coordinator is not None:
        coordinator.lifecycle_manager.mark_task_cancelled(cancelled.id)
    return ApiSuccessResponse(
        data=CancelTaskData(
            task_id=UUID(cancelled.id),
            status=TaskStatus(cancelled.status),
            updated_at=cancelled.updated_at,
        ),
        message="Task cancellation requested",
    )


@router.post(
    "/tasks/{task_id}/retry",
    response_model=ApiSuccessResponse[RetryTaskData],
    responses={
        403: {"model": ApiErrorResponse},
        404: {"model": ApiErrorResponse},
        409: {"model": ApiErrorResponse},
    },
    status_code=status.HTTP_200_OK,
    summary="Retry a failed task",
)
async def retry_task_endpoint(
    task_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user_id: str = Depends(get_current_user_id),
) -> ApiSuccessResponse[RetryTaskData]:
    """Re-queue a FAILED task to QUEUED, resetting retry and debug counters."""
    task = await task_service.get_task_by_id(db, task_id)
    owned_task = _ensure_task_access(task, task_id, current_user_id)
    retried = await task_service.retry_task(db, owned_task)
    await db.commit()
    await db.refresh(retried)
    coordinator = getattr(request.app.state, "runtime_coordinator", None)
    if coordinator is not None:
        coordinator.lifecycle_manager.clear_task_cancellation(retried.id)
    worker = getattr(request.app.state, "task_worker", None)
    if worker is not None:
        if hasattr(worker, "notify"):
            worker.notify()
        elif hasattr(worker, "enqueue"):
            worker.enqueue(retried.id)
    return ApiSuccessResponse(
        data=RetryTaskData(
            task_id=UUID(retried.id),
            status=TaskStatus(retried.status),
            retry_count=retried.retry_count,
            debug_cycle_count=retried.debug_cycle_count,
            updated_at=retried.updated_at,
        ),
        message="Task re-queued for execution",
    )


@router.get(
    "/tasks/{task_id}/events",
    response_model=ApiSuccessResponse[TaskEventsData],
    responses={
        403: {"model": ApiErrorResponse},
        404: {"model": ApiErrorResponse},
    },
    status_code=status.HTTP_200_OK,
    summary="Retrieve task activity event history",
)
async def get_task_events_endpoint(
    task_id: str,
    after_sequence: int = Query(
        default=0,
        ge=0,
        description="Return events with sequence greater than this value.",
    ),
    limit: int = Query(
        default=100,
        ge=1,
        le=500,
        description="Maximum number of events to return (max 500).",
    ),
    db: AsyncSession = Depends(get_db),
    current_user_id: str = Depends(get_current_user_id),
) -> ApiSuccessResponse[TaskEventsData]:
    """Return persistent task event history in ascending sequence order."""
    task = await task_service.get_task_by_id(db, task_id)
    _ensure_task_access(task, task_id, current_user_id)

    events, last_sequence = await task_service.get_task_events(
        db,
        task_id,
        after_sequence=after_sequence,
        limit=limit,
    )
    envelopes = [
        TaskEventEnvelope(
            event_id=e.id,
            task_id=e.task_id,
            sequence=e.sequence,
            type=e.event_type,
            timestamp=e.created_at,
            data=e.payload,
        )
        for e in events
    ]
    return ApiSuccessResponse(
        data=TaskEventsData(
            task_id=task_id,
            events=envelopes,
            last_sequence=last_sequence,
        ),
        message="Task events retrieved",
    )
