"""Background TaskWorker connecting the Task API to the MVP Orchestrator."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from backend.database.models import Task
from backend.orchestrator import OrchestrationEvent, Orchestrator
from backend.schemas.common import EventType, TaskStatus
from backend.services.task_service import record_task_event
from backend.tools.filesystem import FilesystemManager

logger = logging.getLogger(__name__)

_EVENT_TYPE_MAP: dict[str, EventType] = {
    "agent.started": EventType.AGENT_STARTED,
    "agent.completed": EventType.AGENT_COMPLETED,
    "agent.failed": EventType.AGENT_FAILED,
    "tool.completed": EventType.TOOL_COMPLETED,
    "tool.failed": EventType.TOOL_FAILED,
    "pipeline.completed": EventType.TASK_COMPLETED,
    "pipeline.failed": EventType.TASK_FAILED,
    "pipeline.cancelled": EventType.TASK_CANCELLED,
}


class TaskWorker:
    """Async background worker that executes QUEUED tasks via ``Orchestrator``."""

    def __init__(
        self,
        *,
        orchestrator: Orchestrator,
        session_maker: async_sessionmaker[AsyncSession],
        filesystem_manager: FilesystemManager | None = None,
    ) -> None:
        self._orchestrator = orchestrator
        self._session_maker = session_maker
        self._filesystem_manager = filesystem_manager
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._in_flight: set[str] = set()
        self._queued: set[str] = set()
        self._worker_task: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Start the background worker loop if not already running."""
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        """Gracefully stop the background worker loop."""
        if self._worker_task is not None and not self._worker_task.done():
            self._worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker_task
        self._worker_task = None

    def enqueue(self, task_id: str) -> bool:
        """Queue ``task_id`` for execution if not already queued or running."""
        if task_id in self._in_flight or task_id in self._queued:
            return False
        self._queued.add(task_id)
        self._queue.put_nowait(task_id)
        return True

    async def _run_loop(self) -> None:
        while True:
            task_id = await self._queue.get()
            self._queued.discard(task_id)
            try:
                await self.process_task(task_id)
            except Exception:  # noqa: BLE001
                logger.exception("Unhandled error in TaskWorker for task_id=%s", task_id)
            finally:
                self._queue.task_done()

    async def process_task(self, task_id: str) -> None:
        """Execute a single QUEUED task end-to-end and persist all transitions."""
        if task_id in self._in_flight:
            return
        self._in_flight.add(task_id)
        try:
            async with self._session_maker() as db:
                stmt = (
                    select(Task)
                    .options(selectinload(Task.project))
                    .where(Task.id == task_id)
                )
                task = (await db.execute(stmt)).scalar_one_or_none()
                if task is None or task.status != TaskStatus.QUEUED.value:
                    return

                project = task.project
                if self._filesystem_manager is not None:
                    ws_path = (
                        self._filesystem_manager.workspaces_dir / project.workspace_id
                    )
                    if not ws_path.exists():
                        await asyncio.to_thread(
                            self._filesystem_manager.create_workspace,
                            project.workspace_id,
                        )

                constraints: dict[str, Any] = {}
                if task.model_preference:
                    constraints["model_preference"] = task.model_preference

                async def _on_progress(event: OrchestrationEvent) -> None:
                    async with self._session_maker() as ev_db:
                        ev_task = (
                            await ev_db.execute(select(Task).where(Task.id == task_id))
                        ).scalar_one_or_none()
                        if ev_task is None:
                            return
                        if ev_task.status != event.status.value:
                            prev_status = ev_task.status
                            ev_task.status = event.status.value
                            await record_task_event(
                                ev_db,
                                task_id,
                                EventType.TASK_STATUS_CHANGED,
                                {
                                    "from_status": prev_status,
                                    "to_status": event.status.value,
                                },
                            )
                        mapped_type = _EVENT_TYPE_MAP.get(event.event_type)
                        if mapped_type is not None:
                            await record_task_event(
                                ev_db,
                                task_id,
                                mapped_type,
                                {
                                    "message": event.message,
                                    "agent_name": (
                                        event.agent_name.value
                                        if event.agent_name
                                        else None
                                    ),
                                    "planned_task_id": event.planned_task_id,
                                    **event.details,
                                },
                            )
                        await ev_db.commit()

                async def _is_cancelled() -> bool:
                    async with self._session_maker() as chk_db:
                        status_val = (
                            await chk_db.execute(
                                select(Task.status).where(Task.id == task_id)
                            )
                        ).scalar_one_or_none()
                        return status_val == TaskStatus.CANCELLED.value

                result = await self._orchestrator.run_task(
                    user_requirement=task.requirement,
                    project_id=UUID(project.id),
                    task_id=UUID(task.id),
                    workspace_id=project.workspace_id,
                    constraints=constraints,
                    progress_callback=_on_progress,
                    cancellation_check=_is_cancelled,
                )

                await db.refresh(task)
                task.status = result.final_status.value
                task.checkpoint_data = {
                    "planner_output": result.planner_output,
                    "architecture_output": result.architecture_output,
                    "developer_outputs": result.developer_outputs,
                    "testing_outputs": result.testing_outputs,
                }
                task.error_message = "; ".join(result.errors) if result.errors else None
                await db.commit()
        except Exception as exc:  # noqa: BLE001
            logger.exception("TaskWorker failed for task_id=%s", task_id)
            async with self._session_maker() as err_db:
                err_task = (
                    await err_db.execute(select(Task).where(Task.id == task_id))
                ).scalar_one_or_none()
                if err_task is not None and err_task.status not in {
                    TaskStatus.COMPLETED.value,
                    TaskStatus.CANCELLED.value,
                }:
                    err_task.status = TaskStatus.FAILED.value
                    err_task.error_message = str(exc)
                    await record_task_event(
                        err_db,
                        task_id,
                        EventType.TASK_FAILED,
                        {"message": f"Worker error: {exc}"},
                    )
                    await err_db.commit()
        finally:
            self._in_flight.discard(task_id)
