"""Task management service layer using canonical SQLAlchemy models."""

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.api.errors import AppError
from backend.database.models import Project, Task, TaskEvent, utc_now
from backend.schemas.common import EventType, TaskStatus
from backend.schemas.task import CreateTaskRequest

ALLOWED_TRANSITIONS: dict[TaskStatus, set[TaskStatus]] = {
    TaskStatus.PENDING: {TaskStatus.QUEUED, TaskStatus.CANCELLED},
    TaskStatus.QUEUED: {TaskStatus.PLANNING, TaskStatus.FAILED, TaskStatus.CANCELLED},
    TaskStatus.PLANNING: {TaskStatus.ARCHITECTING, TaskStatus.FAILED, TaskStatus.CANCELLED},
    TaskStatus.ARCHITECTING: {TaskStatus.DEVELOPING, TaskStatus.FAILED, TaskStatus.CANCELLED},
    TaskStatus.DEVELOPING: {
        TaskStatus.EXECUTING,
        TaskStatus.TESTING,
        TaskStatus.AWAITING_APPROVAL,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    },
    TaskStatus.EXECUTING: {
        TaskStatus.TESTING,
        TaskStatus.DEVELOPING,
        TaskStatus.DEBUGGING,
        TaskStatus.AWAITING_APPROVAL,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    },
    TaskStatus.TESTING: {
        TaskStatus.REVIEWING,
        TaskStatus.COMPLETED,
        TaskStatus.DEBUGGING,
        TaskStatus.AWAITING_APPROVAL,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    },
    TaskStatus.DEBUGGING: {
        TaskStatus.DEVELOPING,
        TaskStatus.TESTING,
        TaskStatus.AWAITING_APPROVAL,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    },
    TaskStatus.REVIEWING: {
        TaskStatus.COMPLETED,
        TaskStatus.DEVELOPING,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    },
    TaskStatus.AWAITING_APPROVAL: {
        TaskStatus.DEVELOPING,
        TaskStatus.EXECUTING,
        TaskStatus.TESTING,
        TaskStatus.DEBUGGING,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    },
    TaskStatus.FAILED: {TaskStatus.QUEUED},
    TaskStatus.COMPLETED: set(),
    TaskStatus.CANCELLED: set(),
}


def validate_status_transition(
    current_status: str | TaskStatus,
    target_status: TaskStatus,
) -> None:
    """Validate a task state transition against API_CONTRACTS.md Section 3.2."""
    current = (
        current_status
        if isinstance(current_status, TaskStatus)
        else TaskStatus(current_status)
    )
    allowed = ALLOWED_TRANSITIONS.get(current, set())
    if target_status not in allowed:
        raise AppError(
            status_code=409,
            code="INVALID_STATE_TRANSITION",
            message=(
                f"Cannot transition task from '{current.value}' "
                f"to '{target_status.value}'"
            ),
            details={
                "current_status": current.value,
                "target_status": target_status.value,
            },
        )


async def record_task_event(
    db: AsyncSession,
    task_id: str,
    event_type: EventType,
    payload: dict[str, Any],
) -> TaskEvent:
    """Persist a TaskEvent with the next monotonic sequence number for task_id."""
    seq_stmt = select(func.coalesce(func.max(TaskEvent.sequence), 0)).where(
        TaskEvent.task_id == task_id
    )
    current_max = int((await db.execute(seq_stmt)).scalar_one())
    event = TaskEvent(
        task_id=task_id,
        sequence=current_max + 1,
        event_type=event_type.value,
        payload=payload,
    )
    db.add(event)
    await db.flush()
    return event


async def create_task(
    db: AsyncSession,
    project: Project,
    payload: CreateTaskRequest,
) -> Task:
    """Persist a new QUEUED task and its initial task.created lifecycle event."""
    cleaned_requirement = payload.requirement.strip()
    if len(cleaned_requirement) < 10:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="Request validation failed",
            details=[
                {
                    "field": "requirement",
                    "message": "Requirement must contain at least 10 non-whitespace characters",
                }
            ],
        )

    cleaned_model = (
        payload.model_preference.strip()
        if payload.model_preference and payload.model_preference.strip()
        else None
    )

    task = Task(
        project_id=project.id,
        status=TaskStatus.QUEUED.value,
        requirement=cleaned_requirement,
        model_preference=cleaned_model,
    )
    db.add(task)
    await db.flush()

    await record_task_event(
        db,
        task.id,
        EventType.TASK_CREATED,
        {
            "project_id": project.id,
            "status": TaskStatus.QUEUED.value,
            "requirement": task.requirement,
        },
    )

    await db.commit()
    await db.refresh(task)
    return task


async def retry_task(db: AsyncSession, task: Task) -> Task:
    """Re-queue a FAILED task to QUEUED, resetting retry and debug counters.

    Per API_CONTRACTS.md Section 3.3 and Section 5.4 (POST /retry).
    Raises AppError 409 if the task is not in FAILED status.
    """
    validate_status_transition(task.status, TaskStatus.QUEUED)

    previous_status = task.status
    task.status = TaskStatus.QUEUED.value
    task.retry_count = 0
    task.debug_cycle_count = 0
    task.error_message = None
    task.updated_at = utc_now()

    await record_task_event(
        db,
        task.id,
        EventType.TASK_STATUS_CHANGED,
        {
            "previous_status": previous_status,
            "new_status": TaskStatus.QUEUED.value,
            "reason": "User retry request",
        },
    )

    await db.commit()
    await db.refresh(task)
    return task


async def get_task_events(
    db: AsyncSession,
    task_id: str,
    *,
    after_sequence: int = 0,
    limit: int = 100,
) -> tuple[list["TaskEvent"], int]:
    """Return paginated TaskEvents for a task in ascending sequence order.

    Returns (events, last_sequence) where last_sequence is the highest
    sequence number among ALL events for the task (not just the page).
    """
    from sqlalchemy import func

    # Get the global max sequence for pagination metadata
    max_seq_stmt = select(func.coalesce(func.max(TaskEvent.sequence), 0)).where(
        TaskEvent.task_id == task_id
    )
    last_sequence = int((await db.execute(max_seq_stmt)).scalar_one())

    stmt = (
        select(TaskEvent)
        .where(TaskEvent.task_id == task_id, TaskEvent.sequence > after_sequence)
        .order_by(TaskEvent.sequence.asc())
        .limit(limit)
    )
    events = list((await db.execute(stmt)).scalars().all())
    return events, last_sequence


ACTIVE_INTERRUPTABLE_STATUSES: tuple[str, ...] = (
    TaskStatus.PLANNING.value,
    TaskStatus.ARCHITECTING.value,
    TaskStatus.DEVELOPING.value,
    TaskStatus.EXECUTING.value,
    TaskStatus.TESTING.value,
    TaskStatus.DEBUGGING.value,
    TaskStatus.REVIEWING.value,
    TaskStatus.AWAITING_APPROVAL.value,
)


async def claim_next_queued_task(db: AsyncSession) -> Task | None:
    """Claim the oldest QUEUED task by transitioning it to PLANNING.

    Returns None if no QUEUED task is waiting.
    """
    stmt = (
        select(Task)
        .where(Task.status == TaskStatus.QUEUED.value)
        .order_by(Task.created_at.asc(), Task.id.asc())
        .limit(1)
    )
    task = (await db.execute(stmt)).scalar_one_or_none()
    if task is None:
        return None

    validate_status_transition(task.status, TaskStatus.PLANNING)
    previous_status = task.status
    task.status = TaskStatus.PLANNING.value
    task.updated_at = utc_now()

    await record_task_event(
        db,
        task.id,
        EventType.TASK_STATUS_CHANGED,
        {
            "previous_status": previous_status,
            "new_status": TaskStatus.PLANNING.value,
            "reason": "Picked up by background worker",
        },
    )
    await db.commit()
    await db.refresh(task)
    return task


async def is_task_cancelled(db: AsyncSession, task_id: str) -> bool:
    """Return True if the task's current status in SQLite is CANCELLED."""
    stmt = select(Task.status).where(Task.id == task_id)
    status_val = (await db.execute(stmt)).scalar_one_or_none()
    return status_val == TaskStatus.CANCELLED.value


async def transition_task_status(
    db: AsyncSession,
    task_id: str,
    target_status: TaskStatus,
    *,
    reason: str | None = None,
    error_message: str | None = None,
    extra_event_type: EventType | None = None,
    extra_event_payload: dict[str, Any] | None = None,
) -> Task | None:
    """Transition a task to target_status and persist TaskEvents.

    Respects cancellation: if the task is already CANCELLED, returns it without
    overwriting its status.
    """
    stmt = select(Task).where(Task.id == task_id)
    task = (await db.execute(stmt)).scalar_one_or_none()
    if task is None:
        return None

    if task.status == TaskStatus.CANCELLED.value:
        return task

    validate_status_transition(task.status, target_status)
    previous_status = task.status
    task.status = target_status.value
    task.updated_at = utc_now()
    if error_message is not None:
        task.error_message = error_message

    await record_task_event(
        db,
        task.id,
        EventType.TASK_STATUS_CHANGED,
        {
            "previous_status": previous_status,
            "new_status": target_status.value,
            "reason": reason,
        },
    )

    if extra_event_type is not None:
        await record_task_event(
            db,
            task.id,
            extra_event_type,
            extra_event_payload or {},
        )

    await db.commit()
    await db.refresh(task)
    return task


async def recover_interrupted_tasks(db: AsyncSession) -> int:
    """Sweep active tasks interrupted by server restart to FAILED.

    Per API_CONTRACTS.md Section 3.3 and Section 7.1, preserves checkpoint_data
    and leaves QUEUED tasks untouched.
    """
    stmt = select(Task).where(Task.status.in_(ACTIVE_INTERRUPTABLE_STATUSES))
    interrupted = list((await db.execute(stmt)).scalars().all())
    if not interrupted:
        return 0

    for task in interrupted:
        previous_status = task.status
        task.status = TaskStatus.FAILED.value
        task.error_message = "Task interrupted by server restart"
        task.updated_at = utc_now()

        await record_task_event(
            db,
            task.id,
            EventType.TASK_STATUS_CHANGED,
            {
                "previous_status": previous_status,
                "new_status": TaskStatus.FAILED.value,
                "reason": "SERVER_RESTART_INTERRUPTED",
            },
        )
        await record_task_event(
            db,
            task.id,
            EventType.TASK_FAILED,
            {
                "error_code": "SERVER_RESTART_INTERRUPTED",
                "message": "Task interrupted by server restart",
                "failed_stage": previous_status,
            },
        )

    await db.commit()
    return len(interrupted)


async def list_tasks(
    db: AsyncSession,
    *,
    user_id: str,
    project_id: str | None = None,
    status: TaskStatus | None = None,
    offset: int = 0,
    limit: int = 20,
) -> tuple[list[Task], int]:
    """Return paginated tasks owned by user_id (newest first) and total count."""
    base_filters = [Project.user_id == user_id]
    if project_id is not None:
        base_filters.append(Task.project_id == project_id)
    if status is not None:
        base_filters.append(Task.status == status.value)

    count_stmt = (
        select(func.count())
        .select_from(Task)
        .join(Project, Task.project_id == Project.id)
        .where(*base_filters)
    )
    total = int((await db.execute(count_stmt)).scalar_one())

    stmt = (
        select(Task)
        .join(Project, Task.project_id == Project.id)
        .where(*base_filters)
        .order_by(Task.created_at.desc(), Task.id.desc())
        .offset(offset)
        .limit(limit)
    )
    result = await db.execute(stmt)
    return list(result.scalars().all()), total


async def get_task_by_id(db: AsyncSession, task_id: str) -> Task | None:
    """Return a single task (with its project loaded) by ID, or None if not found."""
    stmt = (
        select(Task)
        .options(selectinload(Task.project))
        .where(Task.id == task_id)
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def cancel_task(
    db: AsyncSession,
    task: Task,
    *,
    reason: str = "Cancelled by user request",
) -> Task:
    """Transition an active or queued task to CANCELLED and record lifecycle events."""
    validate_status_transition(task.status, TaskStatus.CANCELLED)

    previous_status = task.status
    task.status = TaskStatus.CANCELLED.value
    task.updated_at = utc_now()

    await record_task_event(
        db,
        task.id,
        EventType.TASK_STATUS_CHANGED,
        {
            "previous_status": previous_status,
            "new_status": TaskStatus.CANCELLED.value,
            "reason": reason,
        },
    )
    await record_task_event(
        db,
        task.id,
        EventType.TASK_CANCELLED,
        {
            "cancelled_from_status": previous_status,
            "reason": reason,
        },
    )

    await db.commit()
    await db.refresh(task)
    return task


async def retry_task(db: AsyncSession, task: Task) -> Task:
    """Re-queue a FAILED task to QUEUED, resetting retry and debug counters.

    Per API_CONTRACTS.md Section 3.3 and Section 5.4 (POST /retry).
    Raises AppError 409 if the task is not in FAILED status.
    """
    validate_status_transition(task.status, TaskStatus.QUEUED)

    previous_status = task.status
    task.status = TaskStatus.QUEUED.value
    task.retry_count = 0
    task.debug_cycle_count = 0
    task.error_message = None
    task.updated_at = utc_now()

    await record_task_event(
        db,
        task.id,
        EventType.TASK_STATUS_CHANGED,
        {
            "previous_status": previous_status,
            "new_status": TaskStatus.QUEUED.value,
            "reason": "User retry request",
        },
    )

    await db.commit()
    await db.refresh(task)
    return task


async def get_task_events(
    db: AsyncSession,
    task_id: str,
    *,
    after_sequence: int = 0,
    limit: int = 100,
) -> tuple[list["TaskEvent"], int]:
    """Return paginated TaskEvents for a task in ascending sequence order.

    Returns (events, last_sequence) where last_sequence is the highest
    sequence number among ALL events for the task (not just the page).
    """
    from sqlalchemy import func

    # Get the global max sequence for pagination metadata
    max_seq_stmt = select(func.coalesce(func.max(TaskEvent.sequence), 0)).where(
        TaskEvent.task_id == task_id
    )
    last_sequence = int((await db.execute(max_seq_stmt)).scalar_one())

    stmt = (
        select(TaskEvent)
        .where(TaskEvent.task_id == task_id, TaskEvent.sequence > after_sequence)
        .order_by(TaskEvent.sequence.asc())
        .limit(limit)
    )
    events = list((await db.execute(stmt)).scalars().all())
    return events, last_sequence


ACTIVE_INTERRUPTABLE_STATUSES: tuple[str, ...] = (
    TaskStatus.PLANNING.value,
    TaskStatus.ARCHITECTING.value,
    TaskStatus.DEVELOPING.value,
    TaskStatus.EXECUTING.value,
    TaskStatus.TESTING.value,
    TaskStatus.DEBUGGING.value,
    TaskStatus.REVIEWING.value,
    TaskStatus.AWAITING_APPROVAL.value,
)


async def claim_next_queued_task(db: AsyncSession) -> Task | None:
    """Claim the oldest QUEUED task by transitioning it to PLANNING.

    Returns None if no QUEUED task is waiting.
    """
    stmt = (
        select(Task)
        .where(Task.status == TaskStatus.QUEUED.value)
        .order_by(Task.created_at.asc(), Task.id.asc())
        .limit(1)
    )
    task = (await db.execute(stmt)).scalar_one_or_none()
    if task is None:
        return None

    validate_status_transition(task.status, TaskStatus.PLANNING)
    previous_status = task.status
    task.status = TaskStatus.PLANNING.value
    task.updated_at = utc_now()

    await record_task_event(
        db,
        task.id,
        EventType.TASK_STATUS_CHANGED,
        {
            "previous_status": previous_status,
            "new_status": TaskStatus.PLANNING.value,
            "reason": "Picked up by background worker",
        },
    )
    await db.commit()
    await db.refresh(task)
    return task


async def is_task_cancelled(db: AsyncSession, task_id: str) -> bool:
    """Return True if the task's current status in SQLite is CANCELLED."""
    stmt = select(Task.status).where(Task.id == task_id)
    status_val = (await db.execute(stmt)).scalar_one_or_none()
    return status_val == TaskStatus.CANCELLED.value


async def transition_task_status(
    db: AsyncSession,
    task_id: str,
    target_status: TaskStatus,
    *,
    reason: str | None = None,
    error_message: str | None = None,
    extra_event_type: EventType | None = None,
    extra_event_payload: dict[str, Any] | None = None,
) -> Task | None:
    """Transition a task to target_status and persist TaskEvents.

    Respects cancellation: if the task is already CANCELLED, returns it without
    overwriting its status.
    """
    stmt = select(Task).where(Task.id == task_id)
    task = (await db.execute(stmt)).scalar_one_or_none()
    if task is None:
        return None

    if task.status == TaskStatus.CANCELLED.value:
        return task

    validate_status_transition(task.status, target_status)
    previous_status = task.status
    task.status = target_status.value
    task.updated_at = utc_now()
    if error_message is not None:
        task.error_message = error_message

    await record_task_event(
        db,
        task.id,
        EventType.TASK_STATUS_CHANGED,
        {
            "previous_status": previous_status,
            "new_status": target_status.value,
            "reason": reason,
        },
    )

    if extra_event_type is not None:
        await record_task_event(
            db,
            task.id,
            extra_event_type,
            extra_event_payload or {},
        )

    await db.commit()
    await db.refresh(task)
    return task


async def recover_interrupted_tasks(db: AsyncSession) -> int:
    """Sweep active tasks interrupted by server restart to FAILED.

    Per API_CONTRACTS.md Section 3.3 and Section 7.1, preserves checkpoint_data
    and leaves QUEUED tasks untouched.
    """
    stmt = select(Task).where(Task.status.in_(ACTIVE_INTERRUPTABLE_STATUSES))
    interrupted = list((await db.execute(stmt)).scalars().all())
    if not interrupted:
        return 0

    for task in interrupted:
        previous_status = task.status
        task.status = TaskStatus.FAILED.value
        task.error_message = "Task interrupted by server restart"
        task.updated_at = utc_now()

        await record_task_event(
            db,
            task.id,
            EventType.TASK_STATUS_CHANGED,
            {
                "previous_status": previous_status,
                "new_status": TaskStatus.FAILED.value,
                "reason": "SERVER_RESTART_INTERRUPTED",
            },
        )
        await record_task_event(
            db,
            task.id,
            EventType.TASK_FAILED,
            {
                "error_code": "SERVER_RESTART_INTERRUPTED",
                "message": "Task interrupted by server restart",
                "failed_stage": previous_status,
            },
        )

    await db.commit()
    return len(interrupted)
