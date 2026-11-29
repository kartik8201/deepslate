"""Phase 6B: Workspace Lifecycle Integration Manager for DEEPSLATE.

Coordinates project workspace provisioning, Git repository initialization,
Docker sandbox runtime lifecycle, authorized artifact exports, task cancellation,
and failure-safe workspace deletion without duplicating FastAPI routes or
repository services.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
import mimetypes
import os
from pathlib import Path
import shutil
import stat
import threading
import time
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

from backend.tools.docker_manager import (
    ContainerConfig,
    ContainerInfo,
    ContainerNotFoundError,
    ContainerStatus,
    DockerDaemonUnavailableError,
    DockerManager,
    DockerManagerError,
)
from backend.tools.export_manager import (
    ExportConfig,
    ExportError,
    ExportManager,
    ExportMetadata,
)
from backend.tools.filesystem import (
    FilesystemError,
    FilesystemManager,
    PathSecurityError,
    SymlinkEscapeError,
    WorkspaceFileNotFoundError,
)
from backend.tools.git_manager import (
    GitCheckpointResult,
    GitError,
    GitManager,
    GitRepoInfo,
)
from backend.tools.terminal import (
    ExecutionRequest,
    ExecutionResult,
    OutputCallback,
    TerminalManager,
)
from backend.tools.testing import (
    TestFramework,
    TestingManager,
    TestReport,
)


class WorkspaceState(str):
    """Lifecycle states for an isolated workspace."""

    ACTIVE = "active"
    DELETING = "deleting"
    DELETED = "deleted"


class LifecycleOperationStatus(str):
    """Completion states for multi-step initialization or deletion operations."""

    COMPLETED = "completed"
    ROLLED_BACK = "rolled_back"
    PARTIAL_FAILURE = "partial_failure"


# ---------------------------------------------------------------------------
# Typed Exceptions
# ---------------------------------------------------------------------------


class WorkspaceLifecycleError(Exception):
    """Base exception for workspace lifecycle orchestration failures."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "WORKSPACE_LIFECYCLE_ERROR",
        details: Any | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


class WorkspaceAuthorizationError(WorkspaceLifecycleError):
    """Raised when an actor attempts to manage an unowned project workspace."""

    def __init__(self, message: str, *, details: Any | None = None) -> None:
        super().__init__(message, code="FORBIDDEN", details=details)


class WorkspaceDeletedError(WorkspaceLifecycleError):
    """Raised when an operation targets a workspace that has been deleted."""

    def __init__(self, message: str, *, details: Any | None = None) -> None:
        super().__init__(message, code="WORKSPACE_DELETED", details=details)


class WorkspaceDeletionInProgressError(WorkspaceLifecycleError):
    """Raised when an operation races with an active workspace deletion."""

    def __init__(self, message: str, *, details: Any | None = None) -> None:
        super().__init__(message, code="WORKSPACE_DELETING", details=details)


class WorkspaceTaskCancelledError(WorkspaceLifecycleError):
    """Raised when a cancelled or timed-out task attempts further workspace mutation."""

    def __init__(self, message: str, *, details: Any | None = None) -> None:
        super().__init__(message, code="TASK_CANCELLED", details=details)


class WorkspaceInitializationError(WorkspaceLifecycleError):
    """Raised when workspace initialization fails, recording rollback outcome."""

    def __init__(
        self,
        message: str,
        *,
        rolled_back: bool,
        rollback_errors: list[str] | None = None,
        details: Any | None = None,
    ) -> None:
        super().__init__(message, code="WORKSPACE_INIT_FAILED", details=details)
        self.rolled_back = rolled_back
        self.rollback_errors = rollback_errors or []


class ActiveExecutionConflictError(WorkspaceLifecycleError):
    """Raised when deletion cannot drain active executions and force=False."""

    def __init__(self, message: str, *, details: Any | None = None) -> None:
        super().__init__(message, code="ACTIVE_EXECUTION_CONFLICT", details=details)


class WorkspaceCleanupError(WorkspaceLifecycleError):
    """Raised when workspace deletion fails partway (e.g., Docker cleanup failure)."""

    def __init__(
        self,
        message: str,
        *,
        partial_result: WorkspaceDeletionResult,
        details: Any | None = None,
    ) -> None:
        super().__init__(message, code="WORKSPACE_CLEANUP_FAILED", details=details)
        self.partial_result = partial_result


class ArtifactAccessError(WorkspaceLifecycleError):
    """Raised when an authorized export or artifact download fails validation."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "ARTIFACT_ACCESS_DENIED",
        details: Any | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


# ---------------------------------------------------------------------------
# Contracts & Result Models
# ---------------------------------------------------------------------------


class WorkspaceActor(BaseModel):
    """Authenticated caller or trusted internal system worker context."""

    model_config = ConfigDict(extra="forbid")

    user_id: UUID | str | None = None
    is_system: bool = False


class WorkspaceAccessBinding(BaseModel):
    """Authoritative project/workspace ownership record from the persistence layer."""

    model_config = ConfigDict(extra="forbid")

    project_id: UUID | str
    owner_user_id: UUID | str
    workspace_id: str = Field(min_length=1, max_length=128)
    task_id: UUID | str | None = None


class WorkspaceInitResult(BaseModel):
    """Outcome of integrated workspace, Git, and optional container initialization."""

    project_id: str
    workspace_id: str
    workspace_path: Path
    filesystem_created: bool
    git_initialized: bool
    git_info: GitRepoInfo | None = None
    initial_checkpoint: GitCheckpointResult | None = None
    container_created: bool = False
    container_info: ContainerInfo | None = None
    epoch: int = 1


class WorkspaceShutdownResult(BaseModel):
    """Outcome of halting active tasks and container runtime without removing files."""

    project_id: str
    workspace_id: str
    cancelled_task_ids: list[str] = Field(default_factory=list)
    active_operations_drained: bool = True
    container_stopped: bool = False
    warnings: list[str] = Field(default_factory=list)


class WorkspaceStatusInfo(BaseModel):
    """Combined inspection view across filesystem, Git, container, and execution leases."""

    project_id: str | None = None
    workspace_id: str
    lifecycle_state: str
    epoch: int = 0
    workspace_exists: bool
    git_initialized: bool = False
    git_branch: str | None = None
    git_clean: bool | None = None
    container_status: ContainerStatus | None = None
    container_id: str | None = None
    active_lease_count: int = 0
    active_task_ids: list[str] = Field(default_factory=list)


class TaskCancellationResult(BaseModel):
    """Outcome of signalling cancellation/timeout and halting workspace runtime."""

    task_id: str
    workspace_id: str | None = None
    marked_timed_out: bool = False
    stopped_containers: list[str] = Field(default_factory=list)
    active_operations_remaining: int = 0
    drained: bool = True
    warnings: list[str] = Field(default_factory=list)


class WorkspaceDeletionResult(BaseModel):
    """Outcome of coordinated task stop, container removal, and directory deletion."""

    project_id: str
    workspace_id: str
    status: Literal["completed", "rolled_back", "partial_failure"]
    cancelled_task_ids: list[str] = Field(default_factory=list)
    active_operations_drained: bool = True
    container_stopped: bool = False
    container_removed: bool = False
    filesystem_removed: bool = False
    errors: list[str] = Field(default_factory=list)


class AuthorizedExportResult(BaseModel):
    """Verified ZIP export bundle prepared under ownership and lock guarantees."""

    project_id: str
    workspace_id: str
    task_id: str | None = None
    metadata: ExportMetadata
    archive_path: Path
    verified: bool = True
    media_type: str = "application/zip"
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class ArtifactDownloadHandle(BaseModel):
    """Authorized, path-verified handle ready for API streaming response."""

    project_id: str
    workspace_id: str
    task_id: str | None = None
    file_path: str
    resolved_path: Path
    size_bytes: int
    media_type: str
    checksum_sha256: str | None = None
    verified: bool = True


# ---------------------------------------------------------------------------
# Guard Protocol for ToolRegistry & Orchestrator Integration
# ---------------------------------------------------------------------------


@runtime_checkable
class WorkspaceExecutionGuard(Protocol):
    """Protocol preventing cancelled, timed-out, or deleted tasks from mutating disk."""

    async def assert_execution_allowed(
        self,
        *,
        workspace_id: str,
        task_id: UUID | str | None = None,
        check_filesystem: bool = True,
    ) -> int: ...

    async def enter_execution(
        self,
        *,
        workspace_id: str,
        task_id: UUID | str | None = None,
    ) -> tuple[str, int]: ...

    async def exit_execution(
        self,
        *,
        workspace_id: str,
        lease_id: str,
    ) -> None: ...

    def assert_writable_sync(
        self,
        *,
        workspace_id: str,
        task_id: UUID | str | None = None,
        expected_epoch: int | None = None,
    ) -> None: ...


# ---------------------------------------------------------------------------
# Workspace Lifecycle Service
# ---------------------------------------------------------------------------


class WorkspaceLifecycleManager:
    """Reusable lifecycle coordinator unifying Phases 1-5 for project & task lifecycles."""

    def __init__(
        self,
        *,
        filesystem_manager: FilesystemManager | None = None,
        git_manager: GitManager | None = None,
        docker_manager: DockerManager | None = None,
        terminal_manager: TerminalManager | None = None,
        testing_manager: TestingManager | None = None,
        export_manager: ExportManager | None = None,
        workspaces_dir: str | Path | None = None,
        stop_timeout_seconds: int = 5,
        drain_timeout_seconds: float = 5.0,
    ) -> None:
        if stop_timeout_seconds <= 0:
            raise ValueError("stop_timeout_seconds must be positive")
        if drain_timeout_seconds <= 0:
            raise ValueError("drain_timeout_seconds must be positive")

        self.filesystem = filesystem_manager or FilesystemManager(workspaces_dir=workspaces_dir)
        self.git_manager = git_manager
        self.docker_manager = docker_manager
        self.terminal_manager = terminal_manager
        self.testing_manager = testing_manager
        self.export_manager = export_manager or ExportManager(filesystem_manager=self.filesystem)
        self.stop_timeout_seconds = stop_timeout_seconds
        self.drain_timeout_seconds = drain_timeout_seconds

        # Cross-loop thread-safe coordination state (never ties asyncio primitives to one loop).
        self._coord_lock = threading.RLock()
        self._workspace_states: dict[str, str] = {}
        self._workspace_epochs: dict[str, int] = {}
        self._workspace_owners: dict[str, tuple[str, str]] = {}
        self._cancelled_tasks: set[str] = set()
        self._timed_out_tasks: set[str] = set()
        self._active_leases: dict[str, dict[str, str]] = {}

    # ------------------------------------------------------------------
    # Phase 6A CancellationChecker & WorkspaceExecutionGuard integration
    # ------------------------------------------------------------------

    async def is_cancelled(self, task_id: UUID | str) -> bool:
        """Satisfy ToolRegistry CancellationChecker for both cancellations and timeouts."""
        key = str(task_id)
        with self._coord_lock:
            return key in self._cancelled_tasks or key in self._timed_out_tasks

    async def assert_execution_allowed(
        self,
        *,
        workspace_id: str,
        task_id: UUID | str | None = None,
        check_filesystem: bool = True,
    ) -> int:
        """Verify workspace is active and task is neither cancelled nor timed out."""
        validated_ws = self._validate_workspace_id_str(workspace_id)
        epoch = self._check_state_and_task(validated_ws, task_id=task_id)
        if check_filesystem:
            exists = await asyncio.to_thread(self.filesystem.workspace_exists, validated_ws)
            if not exists:
                with self._coord_lock:
                    if self._workspace_states.get(validated_ws) == WorkspaceState.DELETED:
                        raise WorkspaceDeletedError(
                            f"Workspace '{validated_ws}' has been deleted",
                            details={"workspace_id": validated_ws},
                        )
                raise WorkspaceDeletedError(
                    f"Workspace directory '{validated_ws}' does not exist",
                    details={"workspace_id": validated_ws},
                )
        return epoch

    async def enter_execution(
        self,
        *,
        workspace_id: str,
        task_id: UUID | str | None = None,
    ) -> tuple[str, int]:
        """Acquire an active execution lease if workspace & task permit execution."""
        validated_ws = self._validate_workspace_id_str(workspace_id)
        lease_id = uuid4().hex
        task_key = str(task_id) if task_id is not None else ""
        with self._coord_lock:
            epoch = self._check_state_and_task(validated_ws, task_id=task_id)
            leases = self._active_leases.setdefault(validated_ws, {})
            leases[lease_id] = task_key
        return lease_id, epoch

    async def exit_execution(
        self,
        *,
        workspace_id: str,
        lease_id: str,
    ) -> None:
        """Release a previously acquired workspace execution lease."""
        with self._coord_lock:
            leases = self._active_leases.get(workspace_id)
            if leases is not None:
                leases.pop(lease_id, None)
                if not leases:
                    self._active_leases.pop(workspace_id, None)

    def assert_writable_sync(
        self,
        *,
        workspace_id: str,
        task_id: UUID | str | None = None,
        expected_epoch: int | None = None,
    ) -> None:
        """Synchronous linearizability check safe to call while holding workspace_lock."""
        validated_ws = self._validate_workspace_id_str(workspace_id)
        epoch = self._check_state_and_task(validated_ws, task_id=task_id)
        if expected_epoch is not None and epoch != expected_epoch:
            raise WorkspaceDeletedError(
                f"Workspace '{validated_ws}' generation changed during execution",
                details={"workspace_id": validated_ws, "expected_epoch": expected_epoch, "epoch": epoch},
            )
        if not self.filesystem.workspace_exists(validated_ws):
            raise WorkspaceDeletedError(
                f"Workspace '{validated_ws}' no longer exists on disk",
                details={"workspace_id": validated_ws},
            )

    def register_active_task(self, workspace_id: str, task_id: UUID | str) -> str:
        """Synchronously register an orchestrator-level task lease on ``workspace_id``."""
        validated_ws = self._validate_workspace_id_str(workspace_id)
        lease_id = f"task:{uuid4().hex}"
        with self._coord_lock:
            self._check_state_and_task(validated_ws, task_id=task_id)
            self._active_leases.setdefault(validated_ws, {})[lease_id] = str(task_id)
        return lease_id

    def unregister_active_task(self, workspace_id: str, lease_id: str) -> None:
        """Release a task-level lease registered by :meth:`register_active_task`."""
        with self._coord_lock:
            leases = self._active_leases.get(workspace_id)
            if leases is not None:
                leases.pop(lease_id, None)
                if not leases:
                    self._active_leases.pop(workspace_id, None)

    def mark_task_cancelled(self, task_id: UUID | str) -> None:
        """Immediately record in-process cancellation for cooperative checks."""
        with self._coord_lock:
            self._cancelled_tasks.add(str(task_id))

    def clear_task_cancellation(self, task_id: UUID | str) -> None:
        """Clear cancellation/timeout markers (for explicit authorized task retry)."""
        key = str(task_id)
        with self._coord_lock:
            self._cancelled_tasks.discard(key)
            self._timed_out_tasks.discard(key)

    def get_workspace_state(self, workspace_id: str) -> str | None:
        """Return the tracked lifecycle state for ``workspace_id``, if any."""
        with self._coord_lock:
            return self._workspace_states.get(workspace_id)

    # ------------------------------------------------------------------
    # Workspace Provisioning & Rollback
    # ------------------------------------------------------------------

    async def initialize_workspace(
        self,
        *,
        actor: WorkspaceActor,
        access: WorkspaceAccessBinding,
        create_standard_dirs: bool = True,
        initialize_git: bool = True,
        default_branch: str = "main",
        create_initial_checkpoint: bool = False,
        checkpoint_label: str = "initial",
        initialize_container: bool = False,
        container_config: ContainerConfig | None = None,
    ) -> WorkspaceInitResult:
        """Provision workspace directory, initialize Git, and optionally start container.

        If any sub-step fails, previously created artifacts (container and newly
        created workspace directory) are rolled back before raising.
        """
        self._authorize_access(actor=actor, access=access, operation="initialize_workspace")
        workspace_id = self._validate_workspace_id_str(access.workspace_id)

        with self._coord_lock:
            if self._workspace_states.get(workspace_id) == WorkspaceState.DELETING:
                raise WorkspaceDeletionInProgressError(
                    f"Workspace '{workspace_id}' is currently being deleted",
                    details={"workspace_id": workspace_id},
                )
            next_epoch = self._workspace_epochs.get(workspace_id, 0) + 1
            self._workspace_epochs[workspace_id] = next_epoch
            self._workspace_states[workspace_id] = WorkspaceState.ACTIVE
            self._workspace_owners[workspace_id] = (str(access.project_id), str(access.owner_user_id))

        already_existed = await asyncio.to_thread(self.filesystem.workspace_exists, workspace_id)
        filesystem_created = False
        git_initialized = False
        git_info: GitRepoInfo | None = None
        initial_checkpoint: GitCheckpointResult | None = None
        container_created = False
        container_info: ContainerInfo | None = None

        try:
            def _create_fs_under_lock() -> Path:
                with self.filesystem.workspace_lock(workspace_id):
                    return self.filesystem.create_workspace(
                        workspace_id, create_standard_dirs=create_standard_dirs
                    )

            ws_path = await asyncio.to_thread(_create_fs_under_lock)
            filesystem_created = not already_existed

            if initialize_git and self.git_manager is not None:
                git_info = await self.git_manager.ainit_repo(
                    workspace_id, default_branch=default_branch
                )
                git_initialized = True
                if create_initial_checkpoint:
                    initial_checkpoint = await self.git_manager.acreate_checkpoint(
                        workspace_id,
                        label=checkpoint_label,
                        allow_clean=True,
                    )

            if initialize_container and self.docker_manager is not None:
                container_info = await self.docker_manager.aensure_project_container(
                    workspace_id, config=container_config
                )
                container_created = True

            return WorkspaceInitResult(
                project_id=str(access.project_id),
                workspace_id=workspace_id,
                workspace_path=ws_path,
                filesystem_created=filesystem_created,
                git_initialized=git_initialized,
                git_info=git_info,
                initial_checkpoint=initial_checkpoint,
                container_created=container_created,
                container_info=container_info,
                epoch=next_epoch,
            )
        except Exception as exc:
            rollback_errors: list[str] = []
            if container_created and self.docker_manager is not None:
                try:
                    await self.docker_manager.aremove_container(
                        workspace_id, force=True, ignore_missing=True
                    )
                except Exception as rb_exc:  # noqa: BLE001
                    rollback_errors.append(f"Container rollback failed: {rb_exc}")

            if filesystem_created:
                try:
                    await asyncio.to_thread(self._remove_workspace_dir_locked, workspace_id)
                except Exception as rb_exc:  # noqa: BLE001
                    rollback_errors.append(f"Filesystem rollback failed: {rb_exc}")

            with self._coord_lock:
                self._workspace_states.pop(workspace_id, None)
                self._workspace_owners.pop(workspace_id, None)

            rolled_back = len(rollback_errors) == 0
            raise WorkspaceInitializationError(
                f"Workspace initialization failed for '{workspace_id}': {exc}",
                rolled_back=rolled_back,
                rollback_errors=rollback_errors,
                details={
                    "workspace_id": workspace_id,
                    "filesystem_created": filesystem_created,
                    "git_initialized": git_initialized,
                    "container_created": container_created,
                },
            ) from exc

    async def rollback_initialization(
        self,
        *,
        actor: WorkspaceActor,
        access: WorkspaceAccessBinding,
        remove_container: bool = True,
        remove_files: bool = True,
    ) -> WorkspaceDeletionResult:
        """Roll back a freshly provisioned workspace (e.g., if DB commit failed)."""
        self._authorize_access(actor=actor, access=access, operation="rollback_initialization")
        workspace_id = self._validate_workspace_id_str(access.workspace_id)
        errors: list[str] = []
        container_removed = False
        filesystem_removed = False

        if remove_container and self.docker_manager is not None:
            try:
                await self.docker_manager.aremove_container(
                    workspace_id, force=True, ignore_missing=True
                )
                container_removed = True
            except Exception as exc:  # noqa: BLE001
                errors.append(f"Container rollback error: {exc}")

        if remove_files and not errors:
            try:
                filesystem_removed = await asyncio.to_thread(
                    self._remove_workspace_dir_locked, workspace_id
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"Filesystem rollback error: {exc}")

        with self._coord_lock:
            self._workspace_states[workspace_id] = (
                WorkspaceState.DELETED if not errors else WorkspaceState.DELETING
            )
            self._workspace_epochs[workspace_id] = self._workspace_epochs.get(workspace_id, 0) + 1

        status: Literal["completed", "rolled_back", "partial_failure"] = (
            "partial_failure" if errors else "rolled_back"
        )
        return WorkspaceDeletionResult(
            project_id=str(access.project_id),
            workspace_id=workspace_id,
            status=status,
            container_stopped=container_removed,
            container_removed=container_removed,
            filesystem_removed=filesystem_removed,
            errors=errors,
        )

    # ------------------------------------------------------------------
    # Runtime Provisioning & Task Cancellation
    # ------------------------------------------------------------------

    async def ensure_task_runtime(
        self,
        *,
        actor: WorkspaceActor,
        access: WorkspaceAccessBinding,
        config: ContainerConfig | None = None,
    ) -> ContainerInfo:
        """Authorize access, verify workspace integrity, and start sandbox container."""
        self._authorize_access(actor=actor, access=access, operation="ensure_task_runtime")
        workspace_id = self._validate_workspace_id_str(access.workspace_id)
        await self.assert_execution_allowed(
            workspace_id=workspace_id, task_id=access.task_id, check_filesystem=True
        )
        if self.docker_manager is None:
            raise WorkspaceLifecycleError(
                "DockerManager is not configured", code="DOCKER_UNAVAILABLE"
            )
        return await self.docker_manager.aensure_project_container(workspace_id, config=config)

    async def inspect_container(
        self,
        *,
        actor: WorkspaceActor,
        access: WorkspaceAccessBinding,
    ) -> ContainerInfo | None:
        """Return live container metadata for ``access``, or ``None`` if no container exists."""
        self._authorize_access(actor=actor, access=access, operation="inspect_container")
        workspace_id = self._validate_workspace_id_str(access.workspace_id)
        if self.docker_manager is None:
            raise WorkspaceLifecycleError(
                "DockerManager is not configured", code="DOCKER_UNAVAILABLE"
            )
        try:
            return await self.docker_manager.ainspect_container(workspace_id)
        except ContainerNotFoundError:
            return None

    async def stop_container(
        self,
        *,
        actor: WorkspaceActor,
        access: WorkspaceAccessBinding,
        timeout: int | None = None,
    ) -> ContainerInfo | None:
        """Gracefully stop the project container if present (idempotent when missing)."""
        self._authorize_access(actor=actor, access=access, operation="stop_container")
        workspace_id = self._validate_workspace_id_str(access.workspace_id)
        if self.docker_manager is None:
            raise WorkspaceLifecycleError(
                "DockerManager is not configured", code="DOCKER_UNAVAILABLE"
            )
        try:
            return await self.docker_manager.astop_container(
                workspace_id,
                timeout=timeout if timeout is not None else self.stop_timeout_seconds,
            )
        except ContainerNotFoundError:
            return None

    async def remove_container(
        self,
        *,
        actor: WorkspaceActor,
        access: WorkspaceAccessBinding,
        force: bool = False,
        ignore_missing: bool = True,
    ) -> bool:
        """Remove the project's managed Docker container."""
        self._authorize_access(actor=actor, access=access, operation="remove_container")
        workspace_id = self._validate_workspace_id_str(access.workspace_id)
        if self.docker_manager is None:
            raise WorkspaceLifecycleError(
                "DockerManager is not configured", code="DOCKER_UNAVAILABLE"
            )
        return await self.docker_manager.aremove_container(
            workspace_id, force=force, ignore_missing=ignore_missing
        )

    async def cleanup_abandoned_containers(
        self,
        *,
        actor: WorkspaceActor,
        active_project_ids: Sequence[str] | None = None,
        remove_missing_workspaces: bool = True,
        remove_stopped: bool = False,
        max_idle_seconds: int | None = None,
    ) -> list[str]:
        """Run system-authorized orphan/abandoned container cleanup via DockerManager."""
        if not actor.is_system:
            raise WorkspaceAuthorizationError(
                "Abandoned container cleanup requires trusted system actor privileges"
            )
        if self.docker_manager is None:
            raise WorkspaceLifecycleError(
                "DockerManager is not configured", code="DOCKER_UNAVAILABLE"
            )
        return await self.docker_manager.acleanup_abandoned_containers(
            active_project_ids,
            remove_missing_workspaces=remove_missing_workspaces,
            remove_stopped=remove_stopped,
            max_idle_seconds=max_idle_seconds,
        )

    async def execute_command(
        self,
        *,
        actor: WorkspaceActor,
        access: WorkspaceAccessBinding,
        request: ExecutionRequest,
        on_output: OutputCallback | None = None,
        auto_start_container: bool = False,
    ) -> ExecutionResult:
        """Authorize, lease-guard, and execute an allowlisted container command."""
        self._authorize_access(actor=actor, access=access, operation="execute_command")
        workspace_id = self._validate_workspace_id_str(access.workspace_id)
        if request.project_id != workspace_id:
            raise WorkspaceAuthorizationError(
                "ExecutionRequest workspace_id does not match authoritative access binding",
                details={"request_workspace": request.project_id, "workspace_id": workspace_id},
            )
        if self.terminal_manager is None:
            raise WorkspaceLifecycleError(
                "TerminalManager is not configured", code="TERMINAL_UNAVAILABLE"
            )

        if auto_start_container:
            await self.ensure_task_runtime(actor=actor, access=access)

        lease_id, _ = await self.enter_execution(
            workspace_id=workspace_id, task_id=access.task_id
        )
        try:
            return await self.terminal_manager.aexecute(request, on_output=on_output)
        except asyncio.CancelledError:
            if self.docker_manager is not None:
                try:
                    await asyncio.shield(
                        self.docker_manager.astop_container(workspace_id, timeout=2)
                    )
                except Exception:  # noqa: BLE001
                    pass
            raise
        finally:
            await self.exit_execution(workspace_id=workspace_id, lease_id=lease_id)

    async def run_tests(
        self,
        *,
        actor: WorkspaceActor,
        access: WorkspaceAccessBinding,
        suite: Literal["all", "unit", "integration", "build"] = "all",
        framework: TestFramework | str | None = None,
        target: str | None = None,
        working_dir: str = ".",
        timeout_seconds: int | None = None,
        include_build: bool = False,
        retry_attempt: int = 0,
        require_framework: bool = False,
        on_output: OutputCallback | None = None,
        auto_start_container: bool = False,
    ) -> TestReport:
        """Authorize, lease-guard, and run containerized project tests via TestingManager."""
        self._authorize_access(actor=actor, access=access, operation="run_tests")
        workspace_id = self._validate_workspace_id_str(access.workspace_id)
        if self.testing_manager is None:
            raise WorkspaceLifecycleError(
                "TestingManager is not configured", code="TESTING_UNAVAILABLE"
            )

        if auto_start_container:
            await self.ensure_task_runtime(actor=actor, access=access)

        lease_id, _ = await self.enter_execution(
            workspace_id=workspace_id, task_id=access.task_id
        )
        try:
            return await self.testing_manager.arun_tests(
                workspace_id,
                suite=suite,
                framework=framework,
                target=target,
                working_dir=working_dir,
                timeout_seconds=timeout_seconds,
                include_build=include_build,
                retry_attempt=retry_attempt,
                require_framework=require_framework,
                on_output=on_output,
            )
        except asyncio.CancelledError:
            if self.docker_manager is not None:
                try:
                    await asyncio.shield(
                        self.docker_manager.astop_container(workspace_id, timeout=2)
                    )
                except Exception:  # noqa: BLE001
                    pass
            raise
        finally:
            await self.exit_execution(workspace_id=workspace_id, lease_id=lease_id)

    async def shutdown_workspace(
        self,
        *,
        actor: WorkspaceActor,
        access: WorkspaceAccessBinding,
        active_task_ids: Sequence[UUID | str] = (),
    ) -> WorkspaceShutdownResult:
        """Halt active tasks and stop container runtime while preserving workspace files."""
        self._authorize_access(actor=actor, access=access, operation="shutdown_workspace")
        workspace_id = self._validate_workspace_id_str(access.workspace_id)

        with self._coord_lock:
            tracked_tasks = set(self._active_leases.get(workspace_id, {}).values()) - {""}
            all_task_ids = {str(t) for t in active_task_ids} | tracked_tasks
            self._cancelled_tasks.update(all_task_ids)

        warnings: list[str] = []
        container_stopped = False
        if self.docker_manager is not None:
            try:
                await self.docker_manager.astop_container(
                    workspace_id, timeout=self.stop_timeout_seconds
                )
                container_stopped = True
            except ContainerNotFoundError:
                container_stopped = True
            except DockerManagerError as exc:
                warnings.append(f"Container stop warning: {exc.message}")

        remaining = await self._drain_leases(workspace_id=workspace_id)
        return WorkspaceShutdownResult(
            project_id=str(access.project_id),
            workspace_id=workspace_id,
            cancelled_task_ids=sorted(all_task_ids),
            active_operations_drained=(remaining == 0),
            container_stopped=container_stopped,
            warnings=warnings,
        )

    async def inspect_workspace(
        self,
        *,
        actor: WorkspaceActor,
        access: WorkspaceAccessBinding,
    ) -> WorkspaceStatusInfo:
        """Inspect combined filesystem, Git, container, and active-execution state."""
        self._authorize_access(actor=actor, access=access, operation="inspect_workspace")
        workspace_id = self._validate_workspace_id_str(access.workspace_id)

        with self._coord_lock:
            state = self._workspace_states.get(workspace_id, WorkspaceState.ACTIVE)
            epoch = self._workspace_epochs.get(workspace_id, 0)
            leases = dict(self._active_leases.get(workspace_id, {}))

        ws_exists = await asyncio.to_thread(self.filesystem.workspace_exists, workspace_id)
        git_initialized = False
        git_branch: str | None = None
        git_clean: bool | None = None
        if ws_exists and self.git_manager is not None:
            try:
                git_status = await self.git_manager.aget_status(workspace_id)
                git_initialized = True
                git_branch = git_status.branch
                git_clean = git_status.is_clean
            except GitError:
                git_initialized = False

        container_status: ContainerStatus | None = None
        container_id: str | None = None
        if self.docker_manager is not None:
            try:
                info = await self.docker_manager.ainspect_container(workspace_id)
                container_status = info.status
                container_id = info.container_id
            except (ContainerNotFoundError, DockerManagerError):
                container_status = None

        active_tasks = sorted({t for t in leases.values() if t})
        return WorkspaceStatusInfo(
            project_id=str(access.project_id),
            workspace_id=workspace_id,
            lifecycle_state=state,
            epoch=epoch,
            workspace_exists=ws_exists,
            git_initialized=git_initialized,
            git_branch=git_branch,
            git_clean=git_clean,
            container_status=container_status,
            container_id=container_id,
            active_lease_count=len(leases),
            active_task_ids=active_tasks,
        )

    async def cancel_task_execution(
        self,
        task_id: UUID | str,
        *,
        workspace_id: str | None = None,
        actor: WorkspaceActor | None = None,
        access: WorkspaceAccessBinding | None = None,
        stop_container: bool = True,
        mark_timed_out: bool = False,
    ) -> TaskCancellationResult:
        """Mark a task cancelled/timed out, stop container runtime, and await drain."""
        if access is not None:
            if actor is None:
                raise WorkspaceAuthorizationError(
                    "Actor context is required when access binding is provided"
                )
            self._authorize_access(actor=actor, access=access, operation="cancel_task_execution")
            workspace_id = access.workspace_id

        task_key = str(task_id)
        inferred_workspaces: list[str] = []
        with self._coord_lock:
            self._cancelled_tasks.add(task_key)
            if mark_timed_out:
                self._timed_out_tasks.add(task_key)

            if workspace_id is not None:
                validated_ws = self._validate_workspace_id_str(workspace_id)
                inferred_workspaces.append(validated_ws)
            else:
                for ws, leases in self._active_leases.items():
                    if task_key in leases.values():
                        inferred_workspaces.append(ws)

        stopped_containers: list[str] = []
        warnings: list[str] = []
        if stop_container and self.docker_manager is not None:
            for ws in inferred_workspaces:
                try:
                    info = await self.docker_manager.astop_container(
                        ws, timeout=self.stop_timeout_seconds
                    )
                    stopped_containers.append(info.container_id)
                except ContainerNotFoundError:
                    continue
                except DockerManagerError as exc:
                    warnings.append(f"Failed to stop container for '{ws}': {exc.message}")

        remaining = await self._drain_leases(task_id=task_key, workspace_id=workspace_id)
        return TaskCancellationResult(
            task_id=task_key,
            workspace_id=inferred_workspaces[0] if len(inferred_workspaces) == 1 else workspace_id,
            marked_timed_out=mark_timed_out,
            stopped_containers=stopped_containers,
            active_operations_remaining=remaining,
            drained=(remaining == 0),
            warnings=warnings,
        )

    # ------------------------------------------------------------------
    # Ordered Workspace Deletion (Stop Execution -> Container -> Disk)
    # ------------------------------------------------------------------

    async def delete_workspace(
        self,
        *,
        actor: WorkspaceActor,
        access: WorkspaceAccessBinding,
        active_task_ids: Sequence[UUID | str] = (),
        force: bool = True,
        require_container_cleanup: bool = True,
    ) -> WorkspaceDeletionResult:
        """Safely halt active executions, remove Docker container, and delete workspace dir."""
        self._authorize_access(actor=actor, access=access, operation="delete_workspace")
        workspace_id = self._validate_workspace_id_str(access.workspace_id)

        with self._coord_lock:
            self._workspace_states[workspace_id] = WorkspaceState.DELETING
            self._workspace_epochs[workspace_id] = self._workspace_epochs.get(workspace_id, 0) + 1

            tracked_tasks = set(self._active_leases.get(workspace_id, {}).values()) - {""}
            all_task_ids = {str(t) for t in active_task_ids} | tracked_tasks
            self._cancelled_tasks.update(all_task_ids)

        errors: list[str] = []
        container_stopped = False
        container_removed = False
        filesystem_removed = False

        # Step 1: Stop running container before draining/deleting bind-mounted workspace.
        if self.docker_manager is not None:
            try:
                await self.docker_manager.astop_container(
                    workspace_id, timeout=self.stop_timeout_seconds
                )
                container_stopped = True
            except ContainerNotFoundError:
                container_stopped = True
            except DockerManagerError as exc:
                errors.append(f"Container stop failed: {exc.message}")

        # Step 2: Drain active in-flight workspace leases after stopping the container.
        remaining = await self._drain_leases(workspace_id=workspace_id)
        active_operations_drained = remaining == 0
        if not active_operations_drained and not force:
            raise ActiveExecutionConflictError(
                f"Workspace '{workspace_id}' still has {remaining} active operation(s)",
                details={"workspace_id": workspace_id, "active_operations": remaining},
            )
        if not active_operations_drained:
            errors.append(
                f"{remaining} active execution lease(s) did not drain within {self.drain_timeout_seconds}s"
            )

        # Step 3: Remove container so no container retains mounts on workspace directory.
        if self.docker_manager is not None:
            try:
                await self.docker_manager.aremove_container(
                    workspace_id, force=True, ignore_missing=True
                )
                container_removed = True
            except DockerManagerError as exc:
                errors.append(f"Container removal failed: {exc.message}")
        else:
            container_stopped = True
            container_removed = True

        # Abort filesystem removal if container cleanup is required and failed,
        # preventing orphaned running containers over deleted host directories.
        if errors and require_container_cleanup and not container_removed:
            partial = WorkspaceDeletionResult(
                project_id=str(access.project_id),
                workspace_id=workspace_id,
                status="partial_failure",
                cancelled_task_ids=sorted(all_task_ids),
                active_operations_drained=active_operations_drained,
                container_stopped=container_stopped,
                container_removed=container_removed,
                filesystem_removed=False,
                errors=errors,
            )
            raise WorkspaceCleanupError(
                f"Aborted filesystem removal for '{workspace_id}' because Docker cleanup failed",
                partial_result=partial,
                details={"workspace_id": workspace_id, "errors": errors},
            )

        # Step 4: Remove workspace directory under shared workspace_lock.
        try:
            filesystem_removed = await asyncio.to_thread(
                self._remove_workspace_dir_locked, workspace_id
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Filesystem removal failed: {exc}")

        if errors:
            partial = WorkspaceDeletionResult(
                project_id=str(access.project_id),
                workspace_id=workspace_id,
                status="partial_failure",
                cancelled_task_ids=sorted(all_task_ids),
                active_operations_drained=active_operations_drained,
                container_stopped=container_stopped,
                container_removed=container_removed,
                filesystem_removed=filesystem_removed,
                errors=errors,
            )
            raise WorkspaceCleanupError(
                f"Workspace deletion completed with errors for '{workspace_id}'",
                partial_result=partial,
                details={"workspace_id": workspace_id, "errors": errors},
            )

        with self._coord_lock:
            self._workspace_states[workspace_id] = WorkspaceState.DELETED
            self._workspace_epochs[workspace_id] = self._workspace_epochs.get(workspace_id, 0) + 1
            self._workspace_owners.pop(workspace_id, None)

        return WorkspaceDeletionResult(
            project_id=str(access.project_id),
            workspace_id=workspace_id,
            status="completed",
            cancelled_task_ids=sorted(all_task_ids),
            active_operations_drained=active_operations_drained,
            container_stopped=container_stopped,
            container_removed=container_removed,
            filesystem_removed=filesystem_removed,
            errors=[],
        )

    # ------------------------------------------------------------------
    # Authorized Project Export & Artifact Download
    # ------------------------------------------------------------------

    async def export_workspace(
        self,
        *,
        actor: WorkspaceActor,
        access: WorkspaceAccessBinding,
        config: ExportConfig | None = None,
        export_id: str | None = None,
    ) -> AuthorizedExportResult:
        """Create and integrity-verify an authorized ZIP export for ``access``."""
        self._authorize_access(actor=actor, access=access, operation="export_workspace")
        workspace_id = self._validate_workspace_id_str(access.workspace_id)

        lease_id, expected_epoch = await self.enter_execution(
            workspace_id=workspace_id, task_id=access.task_id
        )
        try:
            def _run_locked_export() -> tuple[ExportMetadata, Path, bool]:
                with self.filesystem.workspace_lock(workspace_id):
                    self.assert_writable_sync(
                        workspace_id=workspace_id,
                        task_id=access.task_id,
                        expected_epoch=expected_epoch,
                    )
                    meta = self.export_manager.export_project(
                        workspace_id, config=config, export_id=export_id
                    )
                    verified = self.export_manager.verify_archive(workspace_id, meta.export_id)
                    archive_path = self.export_manager.get_export_path(
                        workspace_id, meta.export_id
                    )
                    return meta, archive_path, verified

            metadata, archive_path, verified = await asyncio.to_thread(_run_locked_export)
        except ExportError as exc:
            raise ArtifactAccessError(
                exc.message, code=exc.code, details=exc.details
            ) from exc
        finally:
            await self.exit_execution(workspace_id=workspace_id, lease_id=lease_id)

        if not verified:
            raise ArtifactAccessError(
                f"Export archive '{metadata.export_id}' failed integrity verification",
                code="ARTIFACT_CORRUPTED",
                details={"workspace_id": workspace_id, "export_id": metadata.export_id},
            )

        return AuthorizedExportResult(
            project_id=str(access.project_id),
            workspace_id=workspace_id,
            task_id=str(access.task_id) if access.task_id is not None else None,
            metadata=metadata,
            archive_path=archive_path,
            verified=verified,
        )

    async def authorize_artifact_download(
        self,
        *,
        actor: WorkspaceActor,
        access: WorkspaceAccessBinding,
        file_path: str,
        export_id: str | None = None,
    ) -> ArtifactDownloadHandle:
        """Authorize and resolve a safe downloadable file or verified ZIP export."""
        self._authorize_access(actor=actor, access=access, operation="authorize_artifact_download")
        workspace_id = self._validate_workspace_id_str(access.workspace_id)
        await self.assert_execution_allowed(
            workspace_id=workspace_id, task_id=None, check_filesystem=True
        )

        if export_id is not None:
            def _resolve_export() -> ArtifactDownloadHandle:
                with self.filesystem.workspace_lock(workspace_id):
                    meta = self.export_manager.get_export_metadata(workspace_id, export_id)
                    path = self.export_manager.get_export_path(workspace_id, export_id)
                    verified = self.export_manager.verify_archive(workspace_id, export_id)
                    if not verified:
                        raise ArtifactAccessError(
                            f"Archive '{export_id}' failed SHA-256 verification",
                            code="ARTIFACT_CORRUPTED",
                            details={"workspace_id": workspace_id, "export_id": export_id},
                        )
                    return ArtifactDownloadHandle(
                        project_id=str(access.project_id),
                        workspace_id=workspace_id,
                        task_id=str(access.task_id) if access.task_id is not None else None,
                        file_path=meta.file_name,
                        resolved_path=path,
                        size_bytes=path.stat().st_size,
                        media_type="application/zip",
                        checksum_sha256=meta.checksum_sha256,
                        verified=True,
                    )

            try:
                return await asyncio.to_thread(_resolve_export)
            except ExportError as exc:
                raise ArtifactAccessError(
                    exc.message, code=exc.code, details=exc.details
                ) from exc

        def _resolve_workspace_artifact() -> ArtifactDownloadHandle:
            with self.filesystem.workspace_lock(workspace_id):
                ws_root = self.filesystem.get_workspace_path(workspace_id)
                target, rel_posix = self.filesystem._resolve_workspace_path(
                    ws_root,
                    file_path,
                    allow_root=False,
                    allow_internal=False,
                )
                self.filesystem._check_ancestors_for_symlink_escape(ws_root, target, rel_posix)
                if target.is_symlink():
                    self.filesystem._ensure_symlink_safe(ws_root, target, rel_posix)
                if not target.exists() or not target.is_file():
                    raise WorkspaceFileNotFoundError(
                        f"Artifact file '{rel_posix}' was not found",
                        details={"workspace_id": workspace_id, "path": rel_posix},
                    )
                media_type, _ = mimetypes.guess_type(target.name)
                return ArtifactDownloadHandle(
                    project_id=str(access.project_id),
                    workspace_id=workspace_id,
                    task_id=str(access.task_id) if access.task_id is not None else None,
                    file_path=rel_posix,
                    resolved_path=target.resolve(),
                    size_bytes=target.stat().st_size,
                    media_type=media_type or "application/octet-stream",
                    checksum_sha256=None,
                    verified=True,
                )

        try:
            return await asyncio.to_thread(_resolve_workspace_artifact)
        except FilesystemError as exc:
            raise ArtifactAccessError(
                exc.message, code=exc.code, details=exc.details
            ) from exc

    # ------------------------------------------------------------------
    # Internal authorization, locking & cleanup helpers
    # ------------------------------------------------------------------

    def _validate_workspace_id_str(self, workspace_id: str) -> str:
        self.filesystem._validate_workspace_id(workspace_id)
        return workspace_id

    def _authorize_access(
        self,
        *,
        actor: WorkspaceActor,
        access: WorkspaceAccessBinding,
        operation: str,
    ) -> None:
        if not actor.is_system:
            if actor.user_id is None or str(actor.user_id) != str(access.owner_user_id):
                raise WorkspaceAuthorizationError(
                    f"Actor is not authorized to perform '{operation}' on project '{access.project_id}'",
                    details={"project_id": str(access.project_id), "operation": operation},
                )

        with self._coord_lock:
            bound = self._workspace_owners.get(access.workspace_id)
            if bound is not None:
                bound_proj, bound_owner = bound
                if bound_proj != str(access.project_id) or bound_owner != str(access.owner_user_id):
                    raise WorkspaceAuthorizationError(
                        f"Workspace '{access.workspace_id}' is bound to a different project or owner",
                        details={"workspace_id": access.workspace_id, "project_id": str(access.project_id)},
                    )

    def _check_state_and_task(
        self,
        workspace_id: str,
        *,
        task_id: UUID | str | None,
    ) -> int:
        with self._coord_lock:
            state = self._workspace_states.get(workspace_id)
            if state == WorkspaceState.DELETED:
                raise WorkspaceDeletedError(
                    f"Workspace '{workspace_id}' has been deleted",
                    details={"workspace_id": workspace_id},
                )
            if state == WorkspaceState.DELETING:
                raise WorkspaceDeletionInProgressError(
                    f"Workspace '{workspace_id}' deletion is in progress",
                    details={"workspace_id": workspace_id},
                )
            if task_id is not None:
                tkey = str(task_id)
                if tkey in self._cancelled_tasks or tkey in self._timed_out_tasks:
                    raise WorkspaceTaskCancelledError(
                        f"Task '{tkey}' was cancelled or timed out; workspace mutations blocked",
                        details={"task_id": tkey, "workspace_id": workspace_id},
                    )
            return self._workspace_epochs.get(workspace_id, 0)

    async def _drain_leases(
        self,
        *,
        workspace_id: str | None = None,
        task_id: str | None = None,
    ) -> int:
        deadline = time.monotonic() + self.drain_timeout_seconds
        while True:
            remaining = self._count_active_leases(workspace_id=workspace_id, task_id=task_id)
            if remaining == 0 or time.monotonic() >= deadline:
                return remaining
            await asyncio.sleep(0.01)

    def _count_active_leases(
        self,
        *,
        workspace_id: str | None = None,
        task_id: str | None = None,
    ) -> int:
        with self._coord_lock:
            if workspace_id is not None:
                leases = self._active_leases.get(workspace_id, {})
                if task_id is None:
                    return len(leases)
                return sum(1 for t in leases.values() if t == task_id)
            if task_id is not None:
                return sum(
                    1
                    for leases in self._active_leases.values()
                    for t in leases.values()
                    if t == task_id
                )
            return sum(len(leases) for leases in self._active_leases.values())

    def _remove_workspace_dir_locked(self, workspace_id: str) -> bool:
        """Safely delete ``workspaces/{workspace_id}`` while holding its RLock."""
        validated_ws = self._validate_workspace_id_str(workspace_id)
        workspaces_root = self.filesystem.workspaces_dir.resolve()
        raw_target = workspaces_root / validated_ws

        with self.filesystem.workspace_lock(validated_ws):
            is_junction = bool(getattr(os.path, "isjunction", lambda _p: False)(raw_target))
            if os.path.islink(raw_target):
                raw_target.unlink()
                return True
            if is_junction:
                os.rmdir(raw_target)
                return True
            if not raw_target.exists():
                return False

            resolved_target = raw_target.resolve()
            if resolved_target.parent != workspaces_root:
                raise PathSecurityError(
                    f"Workspace path '{raw_target}' resolves outside workspaces root",
                    details={"workspace_id": validated_ws},
                )
            if not resolved_target.is_dir():
                raise SymlinkEscapeError(
                    f"Workspace target '{validated_ws}' is not a regular directory",
                    details={"workspace_id": validated_ws},
                )

            def _handle_readonly(func: Any, path: str, _exc: BaseException) -> None:
                # Git pack files on Windows often carry READONLY bits; clear before unlinking.
                try:
                    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
                    func(path)
                except OSError:
                    raise

            shutil.rmtree(resolved_target, onexc=_handle_readonly)
            return True


WorkspaceLifecycleService = WorkspaceLifecycleManager
