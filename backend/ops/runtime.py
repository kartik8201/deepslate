"""Production runtime coordinator: startup crash recovery, container shutdown, and metrics."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import logging
from pathlib import Path
import shutil
from typing import Any, Literal

import docker
from docker.errors import DockerException, ImageNotFound
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import Settings
from backend.database.models import Project, Task, TaskEvent
from backend.schemas.common import EventType, TaskStatus
from backend.services import task_service
from backend.tools.docker_manager import (
    MANAGED_LABEL_KEY,
    ContainerConfig,
    ContainerStatus,
    DockerManager,
    DockerManagerError,
)
from backend.tools.export_manager import ExportManager
from backend.tools.filesystem import FilesystemManager
from backend.tools.git_manager import GitManager
from backend.tools.terminal import TerminalManager
from backend.tools.testing import TestingManager
from backend.tools.workspace_lifecycle import WorkspaceActor, WorkspaceLifecycleManager

logger = logging.getLogger(__name__)


class DiskUsageSnapshot(BaseModel):
    """Sanitized storage metrics for a managed directory."""

    configured: bool = True
    total_bytes: int = 0
    used_bytes: int = 0
    free_bytes: int = 0
    directory_entries: int = 0


class RuntimeMetricsSnapshot(BaseModel):
    """Operational telemetry snapshot without sensitive credentials or host internals."""

    collected_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    app_env: str
    worker: dict[str, Any] = Field(default_factory=dict)
    tasks: dict[str, int] = Field(default_factory=dict)
    events: dict[str, int] = Field(default_factory=dict)
    containers: dict[str, Any] = Field(default_factory=dict)
    storage: dict[str, DiskUsageSnapshot] = Field(default_factory=dict)


def _create_docker_client(docker_host: str | None) -> docker.DockerClient:
    if docker_host and docker_host.strip():
        return docker.DockerClient(base_url=docker_host.strip(), timeout=5)
    return docker.from_env(timeout=5)


def check_docker_status(docker_host: str | None = None) -> Literal["available", "unavailable"]:
    """Synchronously probe Docker daemon availability via SDK."""
    client: docker.DockerClient | None = None
    try:
        client = _create_docker_client(docker_host)
        return "available" if client.ping() else "unavailable"
    except Exception:
        return "unavailable"
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def check_sandbox_image_available(
    image_name: str,
    docker_host: str | None = None,
) -> Literal["available", "unavailable", "unknown"]:
    """Check whether the configured sandbox image exists on the Docker daemon."""
    client: docker.DockerClient | None = None
    try:
        client = _create_docker_client(docker_host)
        if not client.ping():
            return "unknown"
        client.images.get(image_name)
        return "available"
    except ImageNotFound:
        return "unavailable"
    except DockerException:
        return "unknown"
    except Exception:
        return "unknown"
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def _measure_disk_usage(path: Path) -> DiskUsageSnapshot:
    try:
        path.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(path)
        entries = sum(1 for item in path.iterdir() if item.name != ".gitkeep")
        return DiskUsageSnapshot(
            configured=True,
            total_bytes=usage.total,
            used_bytes=usage.used,
            free_bytes=usage.free,
            directory_entries=entries,
        )
    except OSError:
        return DiskUsageSnapshot(configured=False)


class ProductionRuntimeCoordinator:
    """Coordinates startup recovery, retention cleanup, and graceful shutdown."""

    def __init__(
        self,
        settings: Settings,
        *,
        docker_manager: DockerManager | None = None,
        lifecycle_manager: WorkspaceLifecycleManager | None = None,
    ) -> None:
        self.settings = settings
        self.filesystem = FilesystemManager(workspaces_dir=settings.workspaces_dir)
        self.git_manager = GitManager(filesystem_manager=self.filesystem)
        self.export_manager = ExportManager(filesystem_manager=self.filesystem)

        if docker_manager is not None:
            self.docker_manager = docker_manager
        else:
            default_cfg = ContainerConfig(
                image=settings.docker_sandbox_image,
                nano_cpus=settings.sandbox_nano_cpus,
                mem_limit=settings.sandbox_memory_limit,
                pids_limit=settings.sandbox_pids_limit,
                execution_timeout_seconds=settings.execution_timeout_seconds,
            )
            self.docker_manager = DockerManager(
                filesystem_manager=self.filesystem,
                host_workspaces_dir=settings.docker_host_workspaces_dir,
                default_config=default_cfg,
                client_factory=lambda: _create_docker_client(settings.docker_host),
            )

        self.terminal_manager = TerminalManager(
            docker_manager=self.docker_manager,
            filesystem_manager=self.filesystem,
        )
        self.testing_manager = TestingManager(
            terminal_manager=self.terminal_manager,
            filesystem_manager=self.filesystem,
        )
        self.lifecycle_manager = lifecycle_manager or WorkspaceLifecycleManager(
            filesystem_manager=self.filesystem,
            git_manager=self.git_manager,
            docker_manager=self.docker_manager,
            terminal_manager=self.terminal_manager,
            testing_manager=self.testing_manager,
            export_manager=self.export_manager,
            stop_timeout_seconds=min(settings.graceful_shutdown_timeout_seconds, 30),
        )

    async def startup_recovery(self, db: AsyncSession) -> dict[str, Any]:
        """Run crash-safe startup reconciliation without deleting user workspaces."""
        self.settings.workspaces_dir.mkdir(parents=True, exist_ok=True)
        self.settings.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.settings.backups_dir.mkdir(parents=True, exist_ok=True)
        self.settings.logs_dir.mkdir(parents=True, exist_ok=True)

        interrupted_tasks = await task_service.recover_interrupted_tasks(db)

        project_rows = await db.execute(select(Project.workspace_id))
        active_workspace_ids = [row[0] for row in project_rows.all() if row[0]]
        system_actor = WorkspaceActor(user_id="system", is_system=True)

        removed_containers: list[str] = []
        docker_reachable = False
        try:
            # Never auto-delete workspaces just because they are absent from memory;
            # only remove orphaned containers whose project_id is no longer in DB.
            removed_containers = await self.lifecycle_manager.cleanup_abandoned_containers(
                actor=system_actor,
                active_project_ids=active_workspace_ids,
                remove_missing_workspaces=False,
                remove_stopped=False,
            )
            docker_reachable = True
        except DockerManagerError as exc:
            logger.info("Skipping Docker orphan container sweep on startup: %s", exc.message)
        except Exception as exc:
            logger.warning("Unexpected error during startup container sweep: %s", exc)

        pruned_exports = 0
        for ws_id in active_workspace_ids:
            try:
                if await asyncio.to_thread(self.filesystem.workspace_exists, ws_id):
                    pruned = await self.export_manager.acleanup_exports(
                        ws_id,
                        keep_latest=self.settings.max_exports_per_project,
                        max_age_seconds=self.settings.artifact_retention_hours * 3600,
                    )
                    pruned_exports += len(pruned)
            except Exception as exc:
                logger.warning("Export retention cleanup skipped for %s: %s", ws_id, exc)

        summary = {
            "interrupted_tasks_recovered": interrupted_tasks,
            "active_db_workspaces": len(active_workspace_ids),
            "orphaned_containers_removed": len(removed_containers),
            "pruned_exports": pruned_exports,
            "docker_reachable": docker_reachable,
        }
        logger.info("Startup recovery completed: %s", summary)
        return summary

    async def graceful_shutdown(self) -> dict[str, Any]:
        """Stop running DEEPSLATE sandbox containers on shutdown while keeping workspace files."""
        stopped_containers: list[str] = []
        warnings: list[str] = []
        try:
            containers = await self.docker_manager.alist_managed_containers(all_states=False)
        except DockerManagerError as exc:
            return {"stopped_containers": [], "warnings": [exc.message]}
        except Exception as exc:
            return {"stopped_containers": [], "warnings": [str(exc)]}

        stop_timeout = min(self.settings.graceful_shutdown_timeout_seconds, 15)
        for info in containers:
            if info.status != ContainerStatus.RUNNING:
                continue
            target_id = info.workspace_id or info.project_id or info.container_id
            if not target_id:
                continue
            try:
                await self.docker_manager.astop_container(target_id, timeout=stop_timeout)
                stopped_containers.append(info.container_id)
            except Exception as exc:
                warnings.append(f"Failed to stop container {target_id}: {exc}")

        return {"stopped_containers": stopped_containers, "warnings": warnings}


async def collect_runtime_metrics(
    *,
    db: AsyncSession,
    settings: Settings,
    coordinator: ProductionRuntimeCoordinator,
    worker: Any | None = None,
) -> RuntimeMetricsSnapshot:
    """Gather safe operational metrics across DB, worker, Docker, and storage."""
    status_rows = await db.execute(
        select(Task.status, func.count()).group_by(Task.status)
    )
    raw_counts = {status: int(cnt) for status, cnt in status_rows.all()}
    active_count = sum(
        raw_counts.get(s.value, 0)
        for s in (
            TaskStatus.PLANNING,
            TaskStatus.ARCHITECTING,
            TaskStatus.DEVELOPING,
            TaskStatus.EXECUTING,
            TaskStatus.TESTING,
            TaskStatus.DEBUGGING,
            TaskStatus.REVIEWING,
            TaskStatus.AWAITING_APPROVAL,
        )
    )
    task_metrics = {
        "queued": raw_counts.get(TaskStatus.QUEUED.value, 0),
        "active": active_count,
        "completed": raw_counts.get(TaskStatus.COMPLETED.value, 0),
        "failed": raw_counts.get(TaskStatus.FAILED.value, 0),
        "cancelled": raw_counts.get(TaskStatus.CANCELLED.value, 0),
        "awaiting_approval": raw_counts.get(TaskStatus.AWAITING_APPROVAL.value, 0),
        "total": sum(raw_counts.values()),
    }

    cancelled_events = int(
        (
            await db.execute(
                select(func.count()).where(TaskEvent.event_type == EventType.TASK_CANCELLED.value)
            )
        ).scalar_one()
    )
    failed_events = await db.execute(
        select(TaskEvent.payload).where(TaskEvent.event_type == EventType.TASK_FAILED.value)
    )
    timeout_count = 0
    interrupted_count = 0
    for (payload,) in failed_events.all():
        if isinstance(payload, dict):
            code = str(payload.get("error_code", "")).upper()
            if "TIMEOUT" in code:
                timeout_count += 1
            if code == "SERVER_RESTART_INTERRUPTED":
                interrupted_count += 1

    worker_metrics = (
        worker.health_snapshot()
        if worker is not None and hasattr(worker, "health_snapshot")
        else {
            "running": bool(getattr(worker, "is_running", False)) if worker else False,
            "orchestrator_attached": False,
            "active_task_id": getattr(worker, "active_task_id", None) if worker else None,
            "coordination_mode": "process-local",
        }
    )
    worker_metrics["max_concurrent_tasks"] = settings.max_concurrent_tasks

    docker_status = await asyncio.to_thread(check_docker_status, settings.docker_host)
    image_status = await asyncio.to_thread(
        check_sandbox_image_available,
        settings.docker_sandbox_image,
        settings.docker_host,
    )
    active_containers = 0
    total_managed = 0
    if docker_status == "available":
        try:
            managed = await coordinator.docker_manager.alist_managed_containers(all_states=True)
            total_managed = len(managed)
            active_containers = sum(1 for c in managed if c.status == ContainerStatus.RUNNING)
        except Exception:
            pass

    storage_metrics = {
        "workspaces": await asyncio.to_thread(_measure_disk_usage, settings.workspaces_dir),
        "artifacts": await asyncio.to_thread(_measure_disk_usage, settings.artifacts_dir),
        "backups": await asyncio.to_thread(_measure_disk_usage, settings.backups_dir),
    }

    return RuntimeMetricsSnapshot(
        app_env=settings.app_env,
        worker=worker_metrics,
        tasks=task_metrics,
        events={
            "cancellations": cancelled_events,
            "timeouts": timeout_count,
            "server_interruptions": interrupted_count,
        },
        containers={
            "docker": docker_status,
            "sandbox_image": settings.docker_sandbox_image,
            "sandbox_image_status": image_status,
            "active_running": active_containers,
            "total_managed": total_managed,
            "managed_label": MANAGED_LABEL_KEY,
        },
        storage=storage_metrics,
    )
