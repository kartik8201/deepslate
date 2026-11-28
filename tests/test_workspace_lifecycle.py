"""Comprehensive tests for Phase 6B: Workspace Lifecycle Integration."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import os
from pathlib import Path
import zipfile
from typing import Any
from uuid import UUID, uuid4

import docker
import pytest

from backend.schemas.common import AgentName, ApprovalStatus, ToolName, ToolStatus
from backend.tools.docker_manager import (
    ContainerConfig,
    ContainerInfo,
    ContainerNotFoundError,
    ContainerStatus,
    DockerDaemonUnavailableError,
    DockerManager,
)
from backend.tools.export_manager import ExportManager
from backend.tools.filesystem import FilesystemManager
from backend.tools.git_manager import GitManager, GitOperationError
from backend.tools.registry import ApprovalDecision, ToolRegistry, ToolRequest, ToolTaskContext
from backend.tools.terminal import ExecutionRequest, ExecutionResult, TerminalManager
from backend.tools.workspace_lifecycle import (
    ActiveExecutionConflictError,
    ArtifactAccessError,
    WorkspaceAccessBinding,
    WorkspaceActor,
    WorkspaceAuthorizationError,
    WorkspaceCleanupError,
    WorkspaceDeletedError,
    WorkspaceInitializationError,
    WorkspaceLifecycleManager,
    WorkspaceState,
)


# ---------------------------------------------------------------------------
# Lightweight test doubles preserving real security/ordering behavior
# ---------------------------------------------------------------------------


class FakeDockerLifecycleManager:
    """In-memory stand-in for DockerManager container lifecycle calls."""

    def __init__(
        self,
        *,
        fail_create: bool = False,
        fail_stop: bool = False,
        fail_remove: bool = False,
        daemon_down: bool = False,
    ) -> None:
        self.fail_create = fail_create
        self.fail_stop = fail_stop
        self.fail_remove = fail_remove
        self.daemon_down = daemon_down
        self.containers: dict[str, ContainerInfo] = {}
        self.call_order: list[tuple[str, str]] = []

    def _make_info(self, project_id: str, status: ContainerStatus) -> ContainerInfo:
        cid = f"ctr-{project_id}"
        return ContainerInfo(
            container_id=cid,
            short_id=cid[:12],
            name=f"deepslate-proj-{project_id}",
            project_id=project_id,
            workspace_id=project_id,
            image="deepslate-sandbox:latest",
            status=status,
            running=(status == ContainerStatus.RUNNING),
            workspace_path=f"/tmp/{project_id}",
            labels={"deepslate.project_id": project_id},
            created_at=datetime.now(UTC).isoformat(),
        )

    def validate_project_id(self, project_id: str) -> str:
        return project_id

    async def ainspect_container(self, project_or_container_id: str) -> ContainerInfo:
        if self.daemon_down:
            raise DockerDaemonUnavailableError("Simulated Docker daemon offline")
        existing = self.containers.get(project_or_container_id)
        if existing is None:
            raise ContainerNotFoundError(f"No container for {project_or_container_id}")
        return existing

    async def aensure_project_container(
        self, project_id: str, *, config: ContainerConfig | None = None
    ) -> ContainerInfo:
        self.call_order.append(("ensure_container", project_id))
        if self.fail_create:
            raise DockerDaemonUnavailableError("Simulated Docker create failure")
        info = self._make_info(project_id, ContainerStatus.RUNNING)
        self.containers[project_id] = info
        return info

    async def astop_container(
        self, project_or_container_id: str, *, timeout: int | None = None
    ) -> ContainerInfo:
        self.call_order.append(("stop_container", project_or_container_id))
        if self.daemon_down:
            raise DockerDaemonUnavailableError("Simulated Docker daemon offline")
        if self.fail_stop:
            raise DockerDaemonUnavailableError("Simulated stop failure")
        existing = self.containers.get(project_or_container_id)
        if existing is None:
            raise ContainerNotFoundError(f"No container for {project_or_container_id}")
        stopped = self._make_info(project_or_container_id, ContainerStatus.EXITED)
        self.containers[project_or_container_id] = stopped
        return stopped

    async def aremove_container(
        self,
        project_or_container_id: str,
        *,
        force: bool = False,
        ignore_missing: bool = False,
    ) -> bool:
        self.call_order.append(("remove_container", project_or_container_id))
        if self.daemon_down or self.fail_remove:
            raise DockerDaemonUnavailableError("Simulated Docker remove failure")
        existed = project_or_container_id in self.containers
        if not existed and not ignore_missing:
            raise ContainerNotFoundError(f"No container for {project_or_container_id}")
        self.containers.pop(project_or_container_id, None)
        return existed


class DelayedApprovalService:
    """Pauses human approval while another coroutine cancels or deletes workspace."""

    def __init__(self, on_request_hook: Any, decision: ApprovalStatus = ApprovalStatus.APPROVED) -> None:
        self.on_request_hook = on_request_hook
        self.decision = decision

    async def request_approval(
        self,
        *,
        task_id,
        agent_run_id,
        tool_call_id,
        action_type,
        summary,
        arguments,
    ) -> ApprovalDecision:
        await self.on_request_hook()
        return ApprovalDecision(approval_id=uuid4(), status=self.decision)


def _owner_actor(user_id: str | None = None) -> tuple[WorkspaceActor, WorkspaceAccessBinding]:
    uid = user_id or str(uuid4())
    pid = str(uuid4())
    ws = f"ws-{uuid4().hex[:12]}"
    return (
        WorkspaceActor(user_id=uid),
        WorkspaceAccessBinding(project_id=pid, owner_user_id=uid, workspace_id=ws),
    )


@pytest.fixture
def fs_and_git(tmp_path: Path) -> tuple[FilesystemManager, GitManager, ExportManager]:
    fs = FilesystemManager(workspaces_dir=tmp_path / "workspaces")
    git = GitManager(filesystem_manager=fs)
    export = ExportManager(filesystem_manager=fs)
    return fs, git, export


# ---------------------------------------------------------------------------
# 1. Successful Lifecycle Operations (Create -> Git -> Docker -> Delete)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_workspace_lifecycle_create_runtime_and_ordered_delete(
    fs_and_git: tuple[FilesystemManager, GitManager, ExportManager],
) -> None:
    fs, git, export = fs_and_git
    docker = FakeDockerLifecycleManager()
    lifecycle = WorkspaceLifecycleManager(
        filesystem_manager=fs,
        git_manager=git,
        docker_manager=docker,  # type: ignore[arg-type]
        export_manager=export,
    )
    actor, access = _owner_actor()

    init_res = await lifecycle.initialize_workspace(
        actor=actor,
        access=access,
        initialize_git=True,
        initialize_container=True,
    )
    assert init_res.filesystem_created is True
    assert init_res.git_initialized is True
    assert init_res.container_created is True
    assert init_res.git_info is not None and init_res.git_info.initialized is True
    assert init_res.container_info is not None and init_res.container_info.status == ContainerStatus.RUNNING
    assert (init_res.workspace_path / "src").is_dir()
    assert (init_res.workspace_path / ".git").is_dir()
    assert lifecycle.get_workspace_state(access.workspace_id) == WorkspaceState.ACTIVE

    # Create a Git commit so pack/object files exist on Windows too
    fs.create_file(access.workspace_id, "src/app.py", "print('hello')\n")
    await git.acreate_commit(access.workspace_id, "Initial app")

    del_res = await lifecycle.delete_workspace(
        actor=actor,
        access=access,
        active_task_ids=[uuid4()],
    )
    assert del_res.status == "completed"
    assert del_res.container_stopped is True
    assert del_res.container_removed is True
    assert del_res.filesystem_removed is True
    assert del_res.errors == []
    assert not init_res.workspace_path.exists()
    assert lifecycle.get_workspace_state(access.workspace_id) == WorkspaceState.DELETED

    # Verify stop -> remove happens strictly before deletion completes
    actions = [action for action, _ in docker.call_order]
    assert actions == ["ensure_container", "stop_container", "remove_container"]


# ---------------------------------------------------------------------------
# 2. Partial Initialization Failures & Safe Rollback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_partial_init_failure_rolls_back_filesystem_and_container(
    fs_and_git: tuple[FilesystemManager, GitManager, ExportManager],
) -> None:
    fs, git, export = fs_and_git

    # Case A: Git init fails after workspace directory creation -> directory rolled back
    class FailingGitManager:
        async def ainit_repo(self, project_id: str, *, default_branch: str = "main"):
            raise GitOperationError("Simulated git init failure")

    lifecycle_git_fail = WorkspaceLifecycleManager(
        filesystem_manager=fs,
        git_manager=FailingGitManager(),  # type: ignore[arg-type]
        export_manager=export,
    )
    actor_a, access_a = _owner_actor()
    with pytest.raises(WorkspaceInitializationError) as exc_git:
        await lifecycle_git_fail.initialize_workspace(
            actor=actor_a,
            access=access_a,
            initialize_git=True,
        )
    assert exc_git.value.rolled_back is True
    assert not fs.workspace_exists(access_a.workspace_id)

    # Case B: Docker container init fails after FS + Git succeed -> FS rolled back
    docker_fail = FakeDockerLifecycleManager(fail_create=True)
    lifecycle_docker_fail = WorkspaceLifecycleManager(
        filesystem_manager=fs,
        git_manager=git,
        docker_manager=docker_fail,  # type: ignore[arg-type]
        export_manager=export,
    )
    actor_b, access_b = _owner_actor()
    with pytest.raises(WorkspaceInitializationError) as exc_ctr:
        await lifecycle_docker_fail.initialize_workspace(
            actor=actor_b,
            access=access_b,
            initialize_git=True,
            initialize_container=True,
        )
    assert exc_ctr.value.rolled_back is True
    assert not fs.workspace_exists(access_b.workspace_id)

    # Case C: Explicit rollback after DB commit failure cleans up FS + container
    docker_ok = FakeDockerLifecycleManager()
    lifecycle_ok = WorkspaceLifecycleManager(
        filesystem_manager=fs,
        git_manager=git,
        docker_manager=docker_ok,  # type: ignore[arg-type]
        export_manager=export,
    )
    actor_c, access_c = _owner_actor()
    await lifecycle_ok.initialize_workspace(
        actor=actor_c,
        access=access_c,
        initialize_git=True,
        initialize_container=True,
    )
    rb = await lifecycle_ok.rollback_initialization(actor=actor_c, access=access_c)
    assert rb.status == "rolled_back"
    assert rb.container_removed is True
    assert rb.filesystem_removed is True
    assert not fs.workspace_exists(access_c.workspace_id)


# ---------------------------------------------------------------------------
# 3. Cleanup Failures & Active Execution Conflicts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cleanup_failure_aborts_unsafe_disk_delete_by_default(
    fs_and_git: tuple[FilesystemManager, GitManager, ExportManager],
) -> None:
    fs, git, export = fs_and_git
    docker = FakeDockerLifecycleManager(fail_remove=True)
    lifecycle = WorkspaceLifecycleManager(
        filesystem_manager=fs,
        git_manager=git,
        docker_manager=docker,  # type: ignore[arg-type]
        export_manager=export,
    )
    actor, access = _owner_actor()
    await lifecycle.initialize_workspace(
        actor=actor,
        access=access,
        initialize_git=True,
        initialize_container=True,
    )

    # Strict mode: refuses to unlink host directory if container removal failed
    with pytest.raises(WorkspaceCleanupError) as exc_strict:
        await lifecycle.delete_workspace(
            actor=actor, access=access, require_container_cleanup=True
        )
    assert exc_strict.value.partial_result.status == "partial_failure"
    assert exc_strict.value.partial_result.filesystem_removed is False
    assert fs.workspace_exists(access.workspace_id)

    # Override mode: removes host directory while still reporting partial_failure
    with pytest.raises(WorkspaceCleanupError) as exc_override:
        await lifecycle.delete_workspace(
            actor=actor, access=access, require_container_cleanup=False
        )
    assert exc_override.value.partial_result.status == "partial_failure"
    assert exc_override.value.partial_result.filesystem_removed is True
    assert not fs.workspace_exists(access.workspace_id)


@pytest.mark.asyncio
async def test_delete_respects_active_execution_drain_when_not_forced(
    fs_and_git: tuple[FilesystemManager, GitManager, ExportManager],
) -> None:
    fs, git, export = fs_and_git
    lifecycle = WorkspaceLifecycleManager(
        filesystem_manager=fs,
        git_manager=git,
        export_manager=export,
        drain_timeout_seconds=0.05,
    )
    actor, access = _owner_actor()
    await lifecycle.initialize_workspace(actor=actor, access=access, initialize_git=False)
    lease_id = lifecycle.register_active_task(access.workspace_id, uuid4())

    with pytest.raises(ActiveExecutionConflictError):
        await lifecycle.delete_workspace(actor=actor, access=access, force=False)

    assert fs.workspace_exists(access.workspace_id)
    lifecycle.unregister_active_task(access.workspace_id, lease_id)


# ---------------------------------------------------------------------------
# 4. Concurrent Operations & ToolRegistry Fence Integrity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_multi_project_lifecycle_and_delete_blocks_stale_writes(
    fs_and_git: tuple[FilesystemManager, GitManager, ExportManager],
) -> None:
    fs, git, export = fs_and_git
    docker = FakeDockerLifecycleManager()
    lifecycle = WorkspaceLifecycleManager(
        filesystem_manager=fs,
        git_manager=git,
        docker_manager=docker,  # type: ignore[arg-type]
        export_manager=export,
    )
    actor1, access1 = _owner_actor("user-1")
    actor2, access2 = _owner_actor("user-2")

    await asyncio.gather(
        lifecycle.initialize_workspace(actor=actor1, access=access1, initialize_git=True),
        lifecycle.initialize_workspace(actor=actor2, access=access2, initialize_git=True),
    )

    registry = ToolRegistry(
        filesystem_manager=fs,
        cancellation_checker=lifecycle,
        workspace_guard=lifecycle,
    )
    ctx1 = ToolTaskContext(
        task_id=uuid4(),
        project_id=UUID(access1.project_id),
        workspace_id=access1.workspace_id,
    )
    ctx2 = ToolTaskContext(
        task_id=uuid4(),
        project_id=UUID(access2.project_id),
        workspace_id=access2.workspace_id,
    )

    r1, r2 = await asyncio.gather(
        registry.invoke(
            ToolRequest(
                task_id=ctx1.task_id,
                agent_run_id=uuid4(),
                tool_name=ToolName.CREATE_FILE,
                arguments={"path": "src/main.py", "content": "ONE=1\n"},
                reason="write proj 1",
            ),
            AgentName.DEVELOPER,
            context=ctx1,
        ),
        registry.invoke(
            ToolRequest(
                task_id=ctx2.task_id,
                agent_run_id=uuid4(),
                tool_name=ToolName.CREATE_FILE,
                arguments={"path": "src/main.py", "content": "TWO=2\n"},
                reason="write proj 2",
            ),
            AgentName.DEVELOPER,
            context=ctx2,
        ),
    )
    assert r1.status == ToolStatus.SUCCESS
    assert r2.status == ToolStatus.SUCCESS

    # Delete workspace 1; any subsequent tool mutation for workspace 1 must fail cleanly
    del_res = await lifecycle.delete_workspace(actor=actor1, access=access1)
    assert del_res.status == "completed"

    stale_write = await registry.invoke(
        ToolRequest(
            task_id=ctx1.task_id,
            agent_run_id=uuid4(),
            tool_name=ToolName.CREATE_FILE,
            arguments={"path": "src/ghost.py", "content": "should not exist"},
            reason="stale write after deletion",
        ),
        AgentName.DEVELOPER,
        context=ctx1,
    )
    assert stale_write.status == ToolStatus.DENIED
    assert stale_write.error is not None
    assert stale_write.error.code in {"WORKSPACE_DELETED", "TASK_CANCELLED"}
    assert not fs.workspace_exists(access1.workspace_id)
    assert fs.workspace_exists(access2.workspace_id)


# ---------------------------------------------------------------------------
# 5. Cancellation, Timeouts & Post-Approval Races
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancelled_and_timed_out_tasks_cannot_modify_workspace(
    fs_and_git: tuple[FilesystemManager, GitManager, ExportManager],
) -> None:
    fs, git, export = fs_and_git
    docker = FakeDockerLifecycleManager()
    lifecycle = WorkspaceLifecycleManager(
        filesystem_manager=fs,
        git_manager=git,
        docker_manager=docker,  # type: ignore[arg-type]
        export_manager=export,
    )
    actor, access = _owner_actor()
    await lifecycle.initialize_workspace(
        actor=actor, access=access, initialize_git=False, initialize_container=True
    )
    fs.create_file(access.workspace_id, "src/keep.py", "print('keep')\n")

    task_id = uuid4()
    lease_id = lifecycle.register_active_task(access.workspace_id, task_id)
    lifecycle.unregister_active_task(access.workspace_id, lease_id)

    # Cancel task & verify container stopped
    cancel_res = await lifecycle.cancel_task_execution(
        task_id,
        workspace_id=access.workspace_id,
        actor=actor,
        access=access,
        stop_container=True,
    )
    assert f"ctr-{access.workspace_id}" in cancel_res.stopped_containers
    assert docker.containers[access.workspace_id].status == ContainerStatus.EXITED

    registry = ToolRegistry(
        filesystem_manager=fs,
        cancellation_checker=lifecycle,
        workspace_guard=lifecycle,
    )
    ctx = ToolTaskContext(
        task_id=task_id,
        project_id=UUID(access.project_id),
        workspace_id=access.workspace_id,
    )
    blocked = await registry.invoke(
        ToolRequest(
            task_id=task_id,
            agent_run_id=uuid4(),
            tool_name=ToolName.UPDATE_FILE,
            arguments={"path": "src/keep.py", "content": "corrupted"},
            reason="post-cancel mutation attempt",
        ),
        AgentName.DEVELOPER,
        context=ctx,
    )
    assert blocked.status == ToolStatus.DENIED
    assert blocked.error is not None
    assert blocked.error.code == "TASK_CANCELLED"
    assert fs.read_file(access.workspace_id, "src/keep.py")["content"] == "print('keep')\n"

    # Timed-out task also blocked until explicit authorized retry reset
    timed_out_task = uuid4()
    timeout_res = await lifecycle.cancel_task_execution(
        timed_out_task,
        workspace_id=access.workspace_id,
        mark_timed_out=True,
        stop_container=False,
    )
    assert timeout_res.marked_timed_out is True
    ctx_to = ToolTaskContext(
        task_id=timed_out_task,
        project_id=UUID(access.project_id),
        workspace_id=access.workspace_id,
    )
    blocked_to = await registry.invoke(
        ToolRequest(
            task_id=timed_out_task,
            agent_run_id=uuid4(),
            tool_name=ToolName.CREATE_FILE,
            arguments={"path": "src/after_timeout.py", "content": "nope"},
            reason="post-timeout write attempt",
        ),
        AgentName.DEVELOPER,
        context=ctx_to,
    )
    assert blocked_to.status == ToolStatus.DENIED
    assert blocked_to.error is not None and blocked_to.error.code == "TASK_CANCELLED"

    # Post-approval cancellation race on delete_file must NOT delete the file
    race_task = uuid4()

    async def _cancel_during_approval() -> None:
        await lifecycle.cancel_task_execution(
            race_task, workspace_id=access.workspace_id, stop_container=False
        )

    raced_registry = ToolRegistry(
        filesystem_manager=fs,
        cancellation_checker=lifecycle,
        workspace_guard=lifecycle,
        approval_service=DelayedApprovalService(_cancel_during_approval, ApprovalStatus.APPROVED),
    )
    ctx_race = ToolTaskContext(
        task_id=race_task,
        project_id=UUID(access.project_id),
        workspace_id=access.workspace_id,
    )
    del_attempt = await raced_registry.invoke(
        ToolRequest(
            task_id=race_task,
            agent_run_id=uuid4(),
            tool_name=ToolName.DELETE_FILE,
            arguments={"path": "src/keep.py"},
            reason="delete before cancel",
        ),
        AgentName.DEVELOPER,
        context=ctx_race,
    )
    assert del_attempt.status == ToolStatus.DENIED
    assert del_attempt.error is not None and del_attempt.error.code == "TASK_CANCELLED"
    assert (fs.get_workspace_path(access.workspace_id) / "src/keep.py").exists()


# ---------------------------------------------------------------------------
# 6. Ownership Authorization & Cross-Project Isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unauthorized_actor_and_cross_project_binding_denied(
    fs_and_git: tuple[FilesystemManager, GitManager, ExportManager],
) -> None:
    fs, git, export = fs_and_git
    lifecycle = WorkspaceLifecycleManager(
        filesystem_manager=fs,
        git_manager=git,
        export_manager=export,
    )
    owner_actor, owner_access = _owner_actor("user-alice")
    attacker_actor = WorkspaceActor(user_id="user-mallory")

    # Unauthorized init
    with pytest.raises(WorkspaceAuthorizationError):
        await lifecycle.initialize_workspace(actor=attacker_actor, access=owner_access)
    assert not fs.workspace_exists(owner_access.workspace_id)

    # Owner initializes legitimately
    await lifecycle.initialize_workspace(actor=owner_actor, access=owner_access)
    fs.create_file(owner_access.workspace_id, "src/secret.py", "TOKEN='x'\n")

    # Unauthorized delete / export / artifact download / cancel
    with pytest.raises(WorkspaceAuthorizationError):
        await lifecycle.delete_workspace(actor=attacker_actor, access=owner_access)
    with pytest.raises(WorkspaceAuthorizationError):
        await lifecycle.export_workspace(actor=attacker_actor, access=owner_access)
    with pytest.raises(WorkspaceAuthorizationError):
        await lifecycle.authorize_artifact_download(
            actor=attacker_actor, access=owner_access, file_path="src/secret.py"
        )
    with pytest.raises(WorkspaceAuthorizationError):
        await lifecycle.cancel_task_execution(
            uuid4(), actor=attacker_actor, access=owner_access
        )
    assert fs.workspace_exists(owner_access.workspace_id)

    # Re-binding same workspace_id to another project_id rejected even by same user
    wrong_project_access = WorkspaceAccessBinding(
        project_id=str(uuid4()),
        owner_user_id="user-alice",
        workspace_id=owner_access.workspace_id,
    )
    with pytest.raises(WorkspaceAuthorizationError):
        await lifecycle.export_workspace(actor=owner_actor, access=wrong_project_access)


# ---------------------------------------------------------------------------
# 7. Authorized Exports & Artifact Download Integrity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_authorized_export_and_artifact_download_integrity(
    fs_and_git: tuple[FilesystemManager, GitManager, ExportManager],
) -> None:
    fs, git, export = fs_and_git
    lifecycle = WorkspaceLifecycleManager(
        filesystem_manager=fs,
        git_manager=git,
        export_manager=export,
    )
    actor, access = _owner_actor("user-bob")
    await lifecycle.initialize_workspace(actor=actor, access=access, initialize_git=True)
    fs.create_file(access.workspace_id, "src/main.py", "print('deepslate')\n")
    fs.create_file(access.workspace_id, ".env", "GEMINI_API_KEY=secret_should_not_export\n")

    export_res = await lifecycle.export_workspace(actor=actor, access=access)
    assert export_res.verified is True
    assert export_res.archive_path.is_file()
    with zipfile.ZipFile(export_res.archive_path, "r") as zf:
        names = set(zf.namelist())
        assert "src/main.py" in names
        assert ".env" not in names
        assert not any(n.startswith(".git/") or n.startswith(".deepslate/") for n in names)

    # Export download authorization verifies SHA-256
    zip_handle = await lifecycle.authorize_artifact_download(
        actor=actor,
        access=access,
        file_path=export_res.metadata.file_name,
        export_id=export_res.metadata.export_id,
    )
    assert zip_handle.media_type == "application/zip"
    assert zip_handle.verified is True
    assert zip_handle.checksum_sha256 == export_res.metadata.checksum_sha256

    # Regular source file download authorization
    file_handle = await lifecycle.authorize_artifact_download(
        actor=actor,
        access=access,
        file_path="src/main.py",
    )
    assert file_handle.file_path == "src/main.py"
    assert file_handle.resolved_path.read_text(encoding="utf-8") == "print('deepslate')\n"

    # Internal .deepslate path rejected for direct artifact download
    with pytest.raises(ArtifactAccessError):
        await lifecycle.authorize_artifact_download(
            actor=actor,
            access=access,
            file_path=f".deepslate/exports/{export_res.metadata.file_name}",
        )

    # Tampered ZIP archive fails integrity check on download
    export_res.archive_path.write_bytes(b"corrupted-zip-bytes")
    with pytest.raises(ArtifactAccessError) as exc_corrupt:
        await lifecycle.authorize_artifact_download(
            actor=actor,
            access=access,
            file_path=export_res.metadata.file_name,
            export_id=export_res.metadata.export_id,
        )
    assert exc_corrupt.value.code == "ARTIFACT_CORRUPTED"

    # After workspace deletion, export & download raise WorkspaceDeletedError
    await lifecycle.delete_workspace(actor=actor, access=access)
    with pytest.raises(WorkspaceDeletedError):
        await lifecycle.export_workspace(actor=actor, access=access)


def _live_docker_available() -> tuple[bool, str]:
    image = os.environ.get("DEEPSLATE_TEST_DOCKER_IMAGE", "alpine:3.20")
    try:
        client = docker.from_env()
        if not client.ping():
            return False, image
        client.images.get(image)
        return True, image
    except Exception:
        return False, image


_HAS_LIVE_DOCKER, _LIVE_IMAGE = _live_docker_available()


@pytest.mark.integration
@pytest.mark.skipif(
    not _HAS_LIVE_DOCKER,
    reason="Live Docker daemon or DEEPSLATE_TEST_DOCKER_IMAGE not available",
)
@pytest.mark.asyncio
async def test_live_workspace_lifecycle_git_docker_export_and_cleanup(
    docker_bind_workspaces_dir: Path,
) -> None:
    fs = FilesystemManager(workspaces_dir=docker_bind_workspaces_dir)
    git = GitManager(filesystem_manager=fs)
    docker_mgr = DockerManager(
        filesystem_manager=fs,
        default_config=ContainerConfig(image=_LIVE_IMAGE, command=["sleep", "30"]),
    )
    export = ExportManager(filesystem_manager=fs)
    terminal = TerminalManager(docker_manager=docker_mgr, filesystem_manager=fs)
    lifecycle = WorkspaceLifecycleManager(
        filesystem_manager=fs,
        git_manager=git,
        docker_manager=docker_mgr,
        export_manager=export,
    )

    actor, access = _owner_actor("live-user")
    ws_id = f"live-lc-{uuid4().hex[:8]}"
    access = WorkspaceAccessBinding(
        project_id=access.project_id,
        owner_user_id=access.owner_user_id,
        workspace_id=ws_id,
    )

    try:
        init_res = await lifecycle.initialize_workspace(
            actor=actor,
            access=access,
            initialize_git=True,
            initialize_container=True,
        )
        assert init_res.git_initialized is True
        assert init_res.container_info is not None
        assert init_res.container_info.status == ContainerStatus.RUNNING

        registry = ToolRegistry(
            filesystem_manager=fs,
            terminal_manager=terminal,
            cancellation_checker=lifecycle,
            workspace_guard=lifecycle,
        )
        ctx = ToolTaskContext(
            task_id=uuid4(),
            project_id=UUID(access.project_id),
            workspace_id=ws_id,
        )

        # Write a file and verify it inside the live container via python/cat not needed; export + inspect
        create_res = await registry.invoke(
            ToolRequest(
                task_id=ctx.task_id,
                agent_run_id=uuid4(),
                tool_name=ToolName.CREATE_FILE,
                arguments={"path": "src/live.txt", "content": "phase6b-live\n"},
                reason="live lifecycle check",
            ),
            AgentName.DEVELOPER,
            context=ctx,
        )
        assert create_res.status == ToolStatus.SUCCESS

        export_res = await lifecycle.export_workspace(actor=actor, access=access)
        assert export_res.verified is True
        with zipfile.ZipFile(export_res.archive_path, "r") as zf:
            assert "src/live.txt" in zf.namelist()

        # Deleting workspace stops container, removes it, and deletes disk files
        del_res = await lifecycle.delete_workspace(
            actor=actor, access=access, active_task_ids=[ctx.task_id]
        )
        assert del_res.status == "completed"
        assert del_res.container_removed is True
        assert del_res.filesystem_removed is True
        assert not (docker_bind_workspaces_dir / ws_id).exists()
        with pytest.raises(ContainerNotFoundError):
            await docker_mgr.ainspect_container(ws_id)
    finally:
        await docker_mgr.aremove_container(ws_id, force=True, ignore_missing=True)


# ---------------------------------------------------------------------------
# 8. Extended Phase 6B Coverage: Repeated Init, Exec/Test/Timeout & Shutdown
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_repeated_init_preserves_existing_files_and_initial_checkpoint(
    fs_and_git: tuple[FilesystemManager, GitManager, ExportManager],
) -> None:
    fs, git, export = fs_and_git
    docker_ok = FakeDockerLifecycleManager()
    lifecycle = WorkspaceLifecycleManager(
        filesystem_manager=fs,
        git_manager=git,
        docker_manager=docker_ok,  # type: ignore[arg-type]
        export_manager=export,
    )
    actor, access = _owner_actor("user-repeat")

    first = await lifecycle.initialize_workspace(
        actor=actor,
        access=access,
        initialize_git=True,
        create_initial_checkpoint=True,
        checkpoint_label="init",
    )
    assert first.filesystem_created is True
    assert first.git_initialized is True
    assert first.initial_checkpoint is not None and first.initial_checkpoint.tag.startswith("checkpoint/")

    fs.create_file(access.workspace_id, "src/user_work.py", "important = True\n")

    # Idempotent repeated init succeeds and preserves existing file
    second = await lifecycle.initialize_workspace(
        actor=actor,
        access=access,
        initialize_git=True,
        initialize_container=True,
    )
    assert second.filesystem_created is False
    assert fs.read_file(access.workspace_id, "src/user_work.py")["content"] == "important = True\n"

    # If a later init step fails on an ALREADY EXISTING workspace, user files must NOT be wiped
    docker_fail = FakeDockerLifecycleManager(fail_create=True)
    lifecycle_fail = WorkspaceLifecycleManager(
        filesystem_manager=fs,
        git_manager=git,
        docker_manager=docker_fail,  # type: ignore[arg-type]
        export_manager=export,
    )
    with pytest.raises(WorkspaceInitializationError) as exc_info:
        await lifecycle_fail.initialize_workspace(
            actor=actor,
            access=access,
            initialize_git=True,
            initialize_container=True,
        )
    assert exc_info.value.rolled_back is True
    assert fs.workspace_exists(access.workspace_id)
    assert fs.read_file(access.workspace_id, "src/user_work.py")["content"] == "important = True\n"


@pytest.mark.asyncio
async def test_command_execution_callbacks_timeout_and_workspace_inspection(
    fs_and_git: tuple[FilesystemManager, GitManager, ExportManager],
) -> None:
    from backend.tools.terminal import ExecutionResult
    from backend.tools.testing import TestingManager

    fs, git, export = fs_and_git
    docker_ok = FakeDockerLifecycleManager()

    class StubTerminal(TerminalManager):
        def __init__(self, *, mode: str = "ok") -> None:
            self.mode = mode
            self.filesystem = fs
            self.docker_manager = docker_ok  # type: ignore[assignment]
            self.auto_start = False
            self.stop_on_timeout = True
            self.max_output_bytes = 1_048_576
            self.started_event = asyncio.Event()

        async def aexecute(self, request: ExecutionRequest, *, on_output=None) -> ExecutionResult:
            self.started_event.set()
            now = datetime.now(UTC)
            if self.mode == "slow_ok":
                await asyncio.sleep(0.08)
                if on_output is not None:
                    await on_output("stdout", "slow-done\n")
                return ExecutionResult(
                    execution_id=request.execution_id,
                    project_id=request.project_id,
                    workspace_id=request.workspace_id,
                    container_id=f"ctr-{request.project_id}",
                    command=request.command,
                    args=list(request.args),
                    working_dir="/workspace",
                    exit_code=0,
                    stdout="slow-done\n",
                    stderr="",
                    started_at=now,
                    completed_at=now,
                    duration_ms=80,
                    timed_out=False,
                    status="SUCCESS",
                )
            if self.mode == "nonzero":
                if on_output is not None:
                    await on_output("stdout", "partial out\n")
                    await on_output("stderr", "AssertionError\n")
                return ExecutionResult(
                    execution_id=request.execution_id,
                    project_id=request.project_id,
                    workspace_id=request.workspace_id,
                    container_id=f"ctr-{request.project_id}",
                    command=request.command,
                    args=list(request.args),
                    working_dir="/workspace",
                    exit_code=2,
                    stdout="partial out\n",
                    stderr="AssertionError\n",
                    started_at=now,
                    completed_at=now,
                    duration_ms=10,
                    timed_out=False,
                    status="FAILED",
                )
            if self.mode == "timeout":
                if on_output is not None:
                    await on_output("stderr", "Command timed out after 1 seconds")
                return ExecutionResult(
                    execution_id=request.execution_id,
                    project_id=request.project_id,
                    workspace_id=request.workspace_id,
                    container_id=f"ctr-{request.project_id}",
                    command=request.command,
                    args=list(request.args),
                    working_dir="/workspace",
                    exit_code=124,
                    stdout="",
                    stderr="Command timed out after 1 seconds",
                    started_at=now,
                    completed_at=now,
                    duration_ms=1000,
                    timed_out=True,
                    status="TIMEOUT",
                )
            if on_output is not None:
                await on_output("stdout", "hello-out\n")
                await on_output("stderr", "warn-err\n")
            return ExecutionResult(
                execution_id=request.execution_id,
                project_id=request.project_id,
                workspace_id=request.workspace_id,
                container_id=f"ctr-{request.project_id}",
                command=request.command,
                args=list(request.args),
                working_dir="/workspace",
                exit_code=0,
                stdout="hello-out\n",
                stderr="warn-err\n",
                started_at=now,
                completed_at=now,
                duration_ms=5,
                timed_out=False,
                status="SUCCESS",
            )

    term = StubTerminal(mode="ok")
    testing = TestingManager(terminal_manager=term, filesystem_manager=fs)
    lifecycle = WorkspaceLifecycleManager(
        filesystem_manager=fs,
        git_manager=git,
        docker_manager=docker_ok,  # type: ignore[arg-type]
        terminal_manager=term,
        testing_manager=testing,
        export_manager=export,
    )
    actor, access = _owner_actor("user-exec")
    await lifecycle.initialize_workspace(
        actor=actor, access=access, initialize_git=True, initialize_container=True
    )
    fs.create_file(access.workspace_id, "src/app.py", "def f(): return 1\n")

    chunks: list[tuple[str, str]] = []

    async def capture(stream: str, chunk: str) -> None:
        chunks.append((stream, chunk))

    ok_res = await lifecycle.execute_command(
        actor=actor,
        access=access,
        request=ExecutionRequest(workspace_id=access.workspace_id, command="python", args=["src/app.py"]),
        on_output=capture,
    )
    assert ok_res.exit_code == 0
    assert ok_res.status == "SUCCESS"
    assert ("stdout", "hello-out\n") in chunks
    assert ("stderr", "warn-err\n") in chunks

    term.mode = "nonzero"
    fail_res = await lifecycle.execute_command(
        actor=actor,
        access=access,
        request=ExecutionRequest(workspace_id=access.workspace_id, command="pytest"),
    )
    assert fail_res.exit_code == 2
    assert fail_res.status == "FAILED"

    term.mode = "timeout"
    to_res = await lifecycle.execute_command(
        actor=actor,
        access=access,
        request=ExecutionRequest(workspace_id=access.workspace_id, command="pytest", timeout_seconds=1),
    )
    assert to_res.timed_out is True
    assert to_res.status == "TIMEOUT"
    assert to_res.exit_code == 124

    # Status inspection & shutdown (preserves files while stopping container)
    status_before = await lifecycle.inspect_workspace(actor=actor, access=access)
    assert status_before.workspace_exists is True
    assert status_before.git_initialized is True
    assert status_before.container_status == ContainerStatus.RUNNING

    shutdown_res = await lifecycle.shutdown_workspace(actor=actor, access=access)
    assert shutdown_res.container_stopped is True
    assert fs.read_file(access.workspace_id, "src/app.py")["content"] == "def f(): return 1\n"
    assert (await lifecycle.inspect_container(actor=actor, access=access)).status == ContainerStatus.EXITED

    # Repeated delete_workspace is idempotent and preserves authorization check
    first_del = await lifecycle.delete_workspace(actor=actor, access=access)
    second_del = await lifecycle.delete_workspace(actor=actor, access=access)
    assert first_del.status == "completed"
    assert second_del.status == "completed"
    assert second_del.filesystem_removed is False

    # Unauthorized abandoned-container cleanup rejected; traversal workspace_id rejected
    with pytest.raises(WorkspaceAuthorizationError):
        await lifecycle.cleanup_abandoned_containers(actor=actor)
    bad_access = WorkspaceAccessBinding(
        project_id=access.project_id,
        owner_user_id=actor.user_id,
        workspace_id="../evil",
    )
    with pytest.raises(Exception):
        await lifecycle.initialize_workspace(actor=actor, access=bad_access)


@pytest.mark.asyncio
async def test_concurrent_cancellation_during_execution_and_testing(
    fs_and_git: tuple[FilesystemManager, GitManager, ExportManager],
) -> None:
    from backend.tools.terminal import ExecutionResult
    from backend.tools.testing import TestFramework, TestingManager

    fs, git, export = fs_and_git
    docker_ok = FakeDockerLifecycleManager()

    class ActiveTestTerminal(TerminalManager):
        def __init__(self) -> None:
            self.filesystem = fs
            self.docker_manager = docker_ok  # type: ignore[assignment]
            self.auto_start = False
            self.stop_on_timeout = True
            self.max_output_bytes = 1_048_576
            self.in_flight = asyncio.Event()

        async def aexecute(self, request: ExecutionRequest, *, on_output=None) -> ExecutionResult:
            self.in_flight.set()
            await asyncio.sleep(0.08)
            now = datetime.now(UTC)
            return ExecutionResult(
                execution_id=request.execution_id,
                project_id=request.project_id,
                workspace_id=request.workspace_id,
                container_id=f"ctr-{request.project_id}",
                command=request.command,
                args=list(request.args),
                working_dir="/workspace",
                exit_code=0,
                stdout="1 passed in 0.05s\n",
                stderr="",
                started_at=now,
                completed_at=now,
                duration_ms=80,
                timed_out=False,
                status="SUCCESS",
            )

    term = ActiveTestTerminal()
    testing = TestingManager(terminal_manager=term, filesystem_manager=fs)
    lifecycle = WorkspaceLifecycleManager(
        filesystem_manager=fs,
        git_manager=git,
        docker_manager=docker_ok,  # type: ignore[arg-type]
        terminal_manager=term,
        testing_manager=testing,
        export_manager=export,
    )
    task_exec = uuid4()
    uid = str(uuid4())
    actor = WorkspaceActor(user_id=uid)
    access = WorkspaceAccessBinding(
        project_id=str(uuid4()),
        owner_user_id=uid,
        workspace_id=f"ws-{uuid4().hex[:10]}",
        task_id=task_exec,
    )
    await lifecycle.initialize_workspace(
        actor=actor, access=access, initialize_git=False, initialize_container=True
    )
    fs.create_file(access.workspace_id, "pytest.ini", "[pytest]\n")
    fs.create_file(access.workspace_id, "tests/test_x.py", "def test_x(): assert True\n")

    # Concurrent cancellation during active execution + container restart + cancellation during testing
    exec_coro = lifecycle.execute_command(
        actor=actor,
        access=access,
        request=ExecutionRequest(workspace_id=access.workspace_id, command="pytest"),
    )

    async def _cancel_both_concurrent() -> tuple[Any, Any]:
        await term.in_flight.wait()
        return await asyncio.gather(
            lifecycle.cancel_task_execution(task_exec, actor=actor, access=access, stop_container=True),
            lifecycle.cancel_task_execution(task_exec, actor=actor, access=access, stop_container=True),
        )

    exec_res, (c1, c2) = await asyncio.gather(exec_coro, _cancel_both_concurrent())
    assert exec_res.status == "SUCCESS"
    assert c1.drained is True and c2.drained is True
    assert docker_ok.containers[access.workspace_id].status == ContainerStatus.EXITED

    # Cancellation during testing (using fresh task ID after restarting container)
    test_task = uuid4()
    test_access = WorkspaceAccessBinding(
        project_id=access.project_id,
        owner_user_id=uid,
        workspace_id=access.workspace_id,
        task_id=test_task,
    )
    await lifecycle.ensure_task_runtime(actor=actor, access=test_access)
    term.in_flight.clear()

    run_tests_coro = lifecycle.run_tests(
        actor=actor, access=test_access, framework=TestFramework.PYTEST
    )

    async def _cancel_during_test():
        await term.in_flight.wait()
        return await lifecycle.cancel_task_execution(
            test_task, actor=actor, access=test_access, stop_container=True
        )

    report, cancel_test_res = await asyncio.gather(run_tests_coro, _cancel_during_test())
    assert report.passed == 1
    assert cancel_test_res.drained is True
    assert fs.read_file(access.workspace_id, "tests/test_x.py")["content"] == "def test_x(): assert True\n"
