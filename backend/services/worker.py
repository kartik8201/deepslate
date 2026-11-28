"""In-process asyncio background worker for executing queued DEEPSLATE tasks."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from backend.schemas.common import EventType, TaskStatus
from backend.services import task_service

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = {
    TaskStatus.COMPLETED.value,
    TaskStatus.FAILED.value,
    TaskStatus.CANCELLED.value,
}


class OrchestratorProtocol(Protocol):
    """Protocol for Kartik's orchestrator entrypoint (API_CONTRACTS.md Section 7.1)."""

    async def run_task(self, task_id: str) -> None:
        """Execute a claimed task through its agent pipeline."""
        ...


class TaskWorker:
    """In-process asyncio worker that claims QUEUED tasks and invokes the orchestrator."""

    def __init__(
        self,
        session_factory: Callable[[], AsyncSession],
        orchestrator: OrchestratorProtocol | None = None,
        *,
        poll_interval_seconds: float = 2.0,
    ) -> None:
        self._session_factory = session_factory
        self._orchestrator = orchestrator
        self._poll_interval_seconds = poll_interval_seconds
        self._wakeup_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._active_task_id: str | None = None

    @property
    def is_running(self) -> bool:
        """Return True if the background worker loop task is active."""
        return self._loop_task is not None and not self._loop_task.done()

    @property
    def active_task_id(self) -> str | None:
        """Return the ID of the task currently being executed, if any."""
        return self._active_task_id

    def start(self) -> None:
        """Start the background worker loop if an orchestrator is configured."""
        if self._orchestrator is None:
            logger.info(
                "TaskWorker not started: no orchestrator configured yet; "
                "tasks will remain QUEUED until an orchestrator is attached."
            )
            return
        if self.is_running:
            return
        self._stop_event.clear()
        self._loop_task = asyncio.create_task(
            self._run_loop(), name="deepslate-task-worker"
        )
        logger.info("TaskWorker started.")

    async def stop(self, *, timeout_seconds: float | None = None) -> None:
        """Signal the worker loop to stop and wait cleanly up to ``timeout_seconds``."""
        self._stop_event.set()
        self._wakeup_event.set()
        if self._loop_task is not None:
            if not self._loop_task.done():
                if timeout_seconds is not None and timeout_seconds > 0:
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(self._loop_task),
                            timeout=timeout_seconds,
                        )
                    except TimeoutError:
                        logger.warning(
                            "TaskWorker did not finish within %.1fs; cancelling worker loop.",
                            timeout_seconds,
                        )
                        self._loop_task.cancel()
                        try:
                            await self._loop_task
                        except asyncio.CancelledError:
                            pass
                else:
                    self._loop_task.cancel()
                    try:
                        await self._loop_task
                    except asyncio.CancelledError:
                        pass
            self._loop_task = None
        logger.info("TaskWorker stopped.")

    def health_snapshot(self) -> dict[str, object]:
        """Return safe runtime worker telemetry for readiness and ops checks."""
        return {
            "running": self.is_running,
            "orchestrator_attached": self._orchestrator is not None,
            "active_task_id": self._active_task_id,
            "poll_interval_seconds": self._poll_interval_seconds,
            "coordination_mode": "process-local",
        }

    def notify(self) -> None:
        """Wake the worker loop immediately when a task is created or retried."""
        self._wakeup_event.set()

    async def _run_loop(self) -> None:
        """Continuously claim and execute QUEUED tasks until stopped."""
        while not self._stop_event.is_set():
            try:
                async with self._session_factory() as db:
                    task = await task_service.claim_next_queued_task(db)

                if task is None:
                    self._wakeup_event.clear()
                    # Re-check stop_event before sleeping
                    if self._stop_event.is_set():
                        break
                    try:
                        await asyncio.wait_for(
                            self._wakeup_event.wait(),
                            timeout=self._poll_interval_seconds,
                        )
                    except TimeoutError:
                        pass
                    continue

                await self._execute_claimed_task(task.id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error in TaskWorker loop")
                await asyncio.sleep(0.5)

    async def _execute_claimed_task(self, task_id: str) -> None:
        """Invoke the orchestrator for a claimed task and handle failures safely."""
        if self._orchestrator is None:
            return

        self._active_task_id = task_id
        try:
            # Respect cancellation before starting execution
            async with self._session_factory() as db:
                if await task_service.is_task_cancelled(db, task_id):
                    logger.info("Skipping cancelled task %s before execution.", task_id)
                    return

            await self._orchestrator.run_task(task_id)
        except asyncio.CancelledError:
            if self._stop_event.is_set():
                raise
            await self._mark_failed_if_active(
                task_id,
                error_code="EXECUTION_CANCELLED",
                message="Task execution was cancelled unexpectedly",
            )
        except Exception as exc:
            logger.exception("Task %s failed during orchestration: %s", task_id, exc)
            await self._mark_failed_if_active(
                task_id,
                error_code="ORCHESTRATOR_ERROR",
                message=str(exc) or exc.__class__.__name__,
            )
        finally:
            self._active_task_id = None

    async def _mark_failed_if_active(
        self,
        task_id: str,
        *,
        error_code: str,
        message: str,
    ) -> None:
        """Transition an active task to FAILED unless already terminal."""
        async with self._session_factory() as db:
            task = await task_service.get_task_by_id(db, task_id)
            if task is None or task.status in TERMINAL_STATUSES:
                return
            previous_stage = task.status
            await task_service.transition_task_status(
                db,
                task_id,
                TaskStatus.FAILED,
                reason=message,
                error_message=message,
                extra_event_type=EventType.TASK_FAILED,
                extra_event_payload={
                    "error_code": error_code,
                    "message": message,
                    "failed_stage": previous_stage,
                },
            )
