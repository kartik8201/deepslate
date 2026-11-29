"""Unified runtime adapter bridging Aman's TaskWorker to Kartik's Orchestrator and Amrit's execution engine."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.config import Settings
from backend.database.models import AgentRun, Task
from backend.llm.gateway import LLMGateway
from backend.ops.runtime import ProductionRuntimeCoordinator
from backend.orchestrator import OrchestrationConfig, OrchestrationEvent, Orchestrator
from backend.schemas.common import AgentName, EventType, TaskStatus, ToolStatus
from backend.services import task_service
from backend.tools.agent_bridge import CompositeCancellationChecker
from backend.tools.audit import ToolAuditLogger
from backend.tools.redaction import redact_secrets, redact_string
from backend.tools.registry import ToolRegistry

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


class DBToolCallPersistence:
    """Persists sanitized ToolCall audit rows into SQLite using ToolAuditLogger."""

    def __init__(self, session_factory: Callable[[], AsyncSession]) -> None:
        self._session_factory = session_factory

    async def save_tool_call(
        self,
        *,
        call_id: UUID,
        task_id: UUID,
        agent_run_id: UUID,
        tool_name: str,
        arguments: dict[str, Any],
        reason: str,
        status: ToolStatus,
        result: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        duration_ms: int | None = None,
    ) -> None:
        async with self._session_factory() as db:
            # ToolCall.agent_run_id has an FK to agent_runs.id; record DB row when AgentRun exists,
            # otherwise fall back to in-memory redacted audit logging without failing tool calls.
            run_exists = (
                await db.execute(select(AgentRun.id).where(AgentRun.id == str(agent_run_id)))
            ).scalar_one_or_none()
            audit = ToolAuditLogger(db_session=db if run_exists is not None else None)
            await audit.record(
                call_id=call_id,
                task_id=task_id,
                agent_run_id=agent_run_id,
                tool_name=tool_name,
                arguments=arguments,
                reason=reason,
                status=status,
                result=result,
                error=error,
                duration_ms=duration_ms or 0,
            )
            if run_exists is not None:
                await db.commit()


class DBEventPublisher:
    """Persists sanitized ToolRegistry events into ``task_events``."""

    def __init__(self, session_factory: Callable[[], AsyncSession]) -> None:
        self._session_factory = session_factory

    async def publish_event(
        self,
        *,
        task_id: UUID,
        event_type: EventType,
        payload: dict[str, Any],
    ) -> None:
        async with self._session_factory() as db:
            await task_service.record_task_event(
                db,
                str(task_id),
                event_type,
                redact_secrets(payload),
            )
            await db.commit()


class OrchestratorTaskAdapter:
    """Implements ``OrchestratorProtocol`` over Kartik's Orchestrator + canonical ToolRegistry."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: Callable[[], AsyncSession],
        coordinator: ProductionRuntimeCoordinator,
        gateway: LLMGateway | None = None,
        tool_registry: ToolRegistry | None = None,
        orchestrator: Orchestrator | None = None,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._coordinator = coordinator

        async def _db_is_cancelled(tid: UUID) -> bool:
            async with self._session_factory() as db:
                return await task_service.is_task_cancelled(db, str(tid))

        self.cancellation_checker = CompositeCancellationChecker(
            coordinator.lifecycle_manager,
            db_is_cancelled=_db_is_cancelled,
        )

        self.tool_registry = tool_registry or ToolRegistry(
            filesystem_manager=coordinator.filesystem,
            terminal_manager=coordinator.terminal_manager,
            testing_manager=coordinator.testing_manager,
            tool_call_persistence=DBToolCallPersistence(session_factory),
            event_publisher=DBEventPublisher(session_factory),
            cancellation_checker=self.cancellation_checker,
            workspace_guard=coordinator.lifecycle_manager,
        )
        self._gateway = gateway or LLMGateway.from_settings(settings)
        self._orchestrator = orchestrator or Orchestrator(
            gateway=self._gateway,
            tool_registry=self.tool_registry,
            config=OrchestrationConfig(
                default_timeout=min(settings.execution_timeout_seconds, 300),
                tool_timeout_seconds=min(settings.execution_timeout_seconds, 300),
            ),
        )

    async def run_task(self, task_id: str) -> None:
        """Execute a claimed task end-to-end and persist status, events, and checkpoints."""
        async with self._session_factory() as db:
            stmt = (
                select(Task)
                .options(selectinload(Task.project))
                .where(Task.id == task_id)
            )
            task = (await db.execute(stmt)).scalar_one_or_none()
            if task is None or task.project is None:
                logger.warning("Skipping unknown task %s in OrchestratorTaskAdapter.", task_id)
                return
            if task.status in {
                TaskStatus.COMPLETED.value,
                TaskStatus.FAILED.value,
                TaskStatus.CANCELLED.value,
            }:
                return
            project = task.project
            user_requirement = task.requirement
            project_id = UUID(project.id)
            task_uuid = UUID(task.id)
            workspace_id = project.workspace_id
            constraints: dict[str, Any] = {}
            if task.model_preference:
                constraints["model_preference"] = task.model_preference

        if not await asyncio.to_thread(
            self._coordinator.filesystem.workspace_exists, workspace_id
        ):
            await asyncio.to_thread(self._coordinator.filesystem.create_workspace, workspace_id)

        try:
            await self._coordinator.git_manager.ainit_repo(workspace_id)
        except Exception as exc:
            logger.debug("Git initialization skipped/reused for %s: %s", workspace_id, exc)

        async def _on_progress(event: OrchestrationEvent) -> None:
            async with self._session_factory() as ev_db:
                ev_task = (
                    await ev_db.execute(select(Task).where(Task.id == task_id))
                ).scalar_one_or_none()
                if ev_task is None or ev_task.status == TaskStatus.CANCELLED.value:
                    return
                is_terminal_pipeline_event = event.event_type in {
                    "pipeline.completed",
                    "pipeline.failed",
                    "pipeline.cancelled",
                }
                if not is_terminal_pipeline_event and ev_task.status != event.status.value:
                    prev_status = ev_task.status
                    ev_task.status = event.status.value
                    await task_service.record_task_event(
                        ev_db,
                        task_id,
                        EventType.TASK_STATUS_CHANGED,
                        {"previous_status": prev_status, "new_status": event.status.value},
                    )
                mapped_type = _EVENT_TYPE_MAP.get(event.event_type)
                if mapped_type is not None and not is_terminal_pipeline_event:
                    await task_service.record_task_event(
                        ev_db,
                        task_id,
                        mapped_type,
                        redact_secrets(
                            {
                                "message": event.message,
                                "agent_name": event.agent_name.value if event.agent_name else None,
                                "planned_task_id": event.planned_task_id,
                                **event.details,
                            }
                        ),
                    )
                await ev_db.commit()

        async def _is_cancelled() -> bool:
            return await self.cancellation_checker.is_cancelled(task_uuid)

        lease_id = self._coordinator.lifecycle_manager.register_active_task(workspace_id, task_uuid)
        try:
            result = await self._orchestrator.run_task(
                user_requirement=user_requirement,
                project_id=project_id,
                task_id=task_uuid,
                workspace_id=workspace_id,
                constraints=constraints,
                progress_callback=_on_progress,
                cancellation_check=_is_cancelled,
            )

            checkpoint_tag: str | None = None
            if result.success:
                try:
                    ckpt = await self._coordinator.git_manager.acreate_checkpoint(
                        workspace_id,
                        label=f"task-{task.id[:8]}",
                        description=f"Automated checkpoint for task {task.id}",
                        allow_clean=True,
                    )
                    checkpoint_tag = ckpt.tag
                except Exception as exc:
                    logger.warning("Post-task Git checkpoint failed for %s: %s", workspace_id, exc)

            async with self._session_factory() as db:
                persisted = await db.get(Task, task_id)
                if persisted is None:
                    return
                previous_status = persisted.status
                persisted.checkpoint_data = redact_secrets(
                    {
                        "planner_output": result.planner_output,
                        "architecture_output": result.architecture_output,
                        "developer_outputs": result.developer_outputs,
                        "testing_outputs": result.testing_outputs,
                        "git_checkpoint": checkpoint_tag,
                    }
                )
                persisted.error_message = (
                    redact_string("; ".join(result.errors)) if result.errors else None
                )
                if persisted.status != TaskStatus.CANCELLED.value:
                    persisted.status = result.final_status.value
                    await task_service.record_task_event(
                        db,
                        task_id,
                        EventType.TASK_STATUS_CHANGED,
                        {
                            "previous_status": previous_status,
                            "new_status": result.final_status.value,
                        },
                    )
                    terminal_event = (
                        EventType.TASK_COMPLETED
                        if result.final_status == TaskStatus.COMPLETED
                        else (
                            EventType.TASK_CANCELLED
                            if result.final_status == TaskStatus.CANCELLED
                            else EventType.TASK_FAILED
                        )
                    )
                    await task_service.record_task_event(
                        db,
                        task_id,
                        terminal_event,
                        redact_secrets(
                            {
                                "message": (
                                    "Orchestration pipeline completed successfully"
                                    if result.success
                                    else (persisted.error_message or "Pipeline ended")
                                ),
                                "git_checkpoint": checkpoint_tag,
                            }
                        ),
                    )
                await db.commit()
        finally:
            await self._coordinator.lifecycle_manager.exit_execution(
                workspace_id=workspace_id,
                lease_id=lease_id,
            )
