"""Comprehensive tests for Phase 6A: ToolRegistry & Execution Engine Adapter."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from backend.schemas.common import AgentName, ApprovalStatus, EventType, ToolName, ToolStatus
from backend.tools.docker_manager import ContainerNotFoundError, DockerManager
from backend.tools.filesystem import FilesystemManager
from backend.tools.registry import (
    PERMISSION_MATRIX,
    ApprovalDecision,
    CreateFileArgs,
    ToolRegistry,
    ToolRequest,
    ToolResponse,
    ToolTaskContext,
)
from backend.tools.terminal import (
    ExecutionRequest,
    ExecutionResult,
    TerminalManager,
)
from backend.tools.testing import TestingManager


# ---------------------------------------------------------------------------
# In-memory test doubles for DI protocols and Phase 2-4 collaborators
# ---------------------------------------------------------------------------


class FakeToolCallPersistence:
    def __init__(self) -> None:
        self.started: list[dict[str, Any]] = []
        self.awaiting_approval: list[UUID] = []
        self.completed: list[dict[str, Any]] = []

    async def record_started(
        self,
        *,
        call_id: UUID,
        task_id: UUID,
        agent_run_id: UUID,
        tool_name: str,
        arguments: dict[str, Any],
        reason: str,
    ) -> None:
        self.started.append(
            {
                "call_id": call_id,
                "task_id": task_id,
                "agent_run_id": agent_run_id,
                "tool_name": tool_name,
                "arguments": arguments,
                "reason": reason,
            }
        )

    async def record_awaiting_approval(self, *, call_id: UUID) -> None:
        self.awaiting_approval.append(call_id)

    async def record_completed(
        self,
        *,
        call_id: UUID,
        status: ToolStatus,
        result: dict[str, Any] | None,
        error: dict[str, Any] | None,
        duration_ms: int,
    ) -> None:
        self.completed.append(
            {
                "call_id": call_id,
                "status": status,
                "result": result,
                "error": error,
                "duration_ms": duration_ms,
            }
        )


class FakeEventPublisher:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def publish(
        self,
        *,
        task_id: UUID,
        event_type: EventType,
        data: dict[str, Any],
    ) -> None:
        self.events.append(
            {
                "task_id": task_id,
                "event_type": event_type,
                "data": data,
            }
        )


class FakeApprovalService:
    def __init__(self, status: ApprovalStatus = ApprovalStatus.APPROVED, comment: str | None = None) -> None:
        self.status = status
        self.comment = comment
        self.calls: list[dict[str, Any]] = []

    async def request_approval(
        self,
        *,
        task_id: UUID,
        agent_run_id: UUID,
        tool_call_id: UUID,
        action_type: str,
        summary: str,
        arguments: dict[str, Any],
    ) -> ApprovalDecision:
        self.calls.append(
            {
                "task_id": task_id,
                "agent_run_id": agent_run_id,
                "tool_call_id": tool_call_id,
                "action_type": action_type,
                "summary": summary,
                "arguments": arguments,
            }
        )
        return ApprovalDecision(
            approval_id=uuid4(),
            status=self.status,
            comment=self.comment,
        )


class FakeExecutionLogProvider:
    def __init__(self, entries: list[dict[str, Any]]) -> None:
        self.entries = entries

    async def get_logs(
        self,
        *,
        task_id: UUID,
        workspace_id: str,
        execution_id: UUID | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        results = self.entries
        if execution_id is not None:
            results = [e for e in results if str(e.get("execution_id")) == str(execution_id)]
        return results[:limit]


class FakeCancellationChecker:
    def __init__(self, cancelled_tasks: set[UUID] | None = None) -> None:
        self.cancelled_tasks = cancelled_tasks or set()

    async def is_cancelled(self, task_id: UUID) -> bool:
        return task_id in self.cancelled_tasks


class FakeTerminalManager(TerminalManager):
    """Test double inheriting TerminalManager validation while stubbing Docker exec."""

    def __init__(
        self,
        filesystem: FilesystemManager,
        *,
        stdout: str = "",
        stderr: str = "",
        exit_code: int = 0,
        status: str = "SUCCESS",
        timed_out: bool = False,
        raise_exc: Exception | None = None,
        delay_seconds: float = 0.0,
        stream_chunks: list[tuple[str, str]] | None = None,
    ) -> None:
        fake_docker = SimpleNamespace(
            validate_project_id=filesystem._validate_workspace_id,
            get_container_by_project=lambda _pid: SimpleNamespace(status="running"),
        )
        super().__init__(docker_manager=fake_docker, filesystem_manager=filesystem)  # type: ignore[arg-type]
        self.stdout = stdout
        self.stderr = stderr
        self.exit_code = exit_code
        self.status = status
        self.timed_out = timed_out
        self.raise_exc = raise_exc
        self.delay_seconds = delay_seconds
        self.stream_chunks = stream_chunks or []
        self.requests: list[ExecutionRequest] = []

    async def aexecute(self, request: ExecutionRequest, *, on_output=None) -> ExecutionResult:
        self.requests.append(request)
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)
        if self.raise_exc is not None:
            raise self.raise_exc
        if on_output is not None:
            for stream, chunk in self.stream_chunks:
                await on_output(stream, chunk)
        now = datetime.now(UTC)
        return ExecutionResult(
            execution_id=request.execution_id,
            project_id=request.workspace_id or "proj-alpha",
            workspace_id=request.workspace_id,
            container_id="ctr-fake-123",
            command=request.command,
            args=list(request.args),
            working_dir=f"/workspace/{request.working_dir}".rstrip("/."),
            status=self.status,  # type: ignore[arg-type]
            exit_code=self.exit_code,
            stdout=self.stdout,
            stderr=self.stderr,
            timed_out=self.timed_out,
            duration_ms=12,
            started_at=now,
            completed_at=now,
        )


def _make_context(
    *,
    task_id: UUID | None = None,
    project_id: UUID | None = None,
    workspace_id: str = "proj-alpha",
    agent_run_id: UUID | None = None,
    default_timeout_seconds: int = 120,
) -> ToolTaskContext:
    return ToolTaskContext(
        task_id=task_id or uuid4(),
        project_id=project_id or uuid4(),
        workspace_id=workspace_id,
        agent_run_id=agent_run_id,
        default_timeout_seconds=default_timeout_seconds,
    )


def _make_request(
    context: ToolTaskContext,
    tool_name: ToolName | str,
    arguments: dict[str, Any] | None = None,
    *,
    reason: str = "Unit test tool invocation",
    agent_run_id: UUID | None = None,
) -> ToolRequest:
    return ToolRequest(
        task_id=context.task_id,
        agent_run_id=agent_run_id or context.agent_run_id or uuid4(),
        tool_name=tool_name,
        arguments=arguments or {},
        reason=reason,
    )


@pytest.fixture
def fs_manager(tmp_path: Path) -> FilesystemManager:
    fs = FilesystemManager(workspaces_dir=tmp_path / "workspaces")
    fs.create_workspace("proj-alpha")
    fs.create_workspace("proj-beta")
    return fs


# ---------------------------------------------------------------------------
# 1. Valid Tool Invocation + Persistence + Eventing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_valid_filesystem_tool_lifecycle_and_events(fs_manager: FilesystemManager) -> None:
    persistence = FakeToolCallPersistence()
    events = FakeEventPublisher()
    registry = ToolRegistry(
        filesystem_manager=fs_manager,
        tool_call_persistence=persistence,
        event_publisher=events,
    )
    ctx = _make_context(workspace_id="proj-alpha", agent_run_id=uuid4())

    create_req = _make_request(
        ctx,
        ToolName.CREATE_FILE,
        {"path": "src/app.py", "content": "print('hello')\n", "overwrite": False},
    )
    create_res = await registry.invoke(create_req, AgentName.DEVELOPER, context=ctx)
    assert isinstance(create_res, ToolResponse)
    assert create_res.status == ToolStatus.SUCCESS
    assert create_res.error is None
    assert create_res.result["path"] == "src/app.py"

    read_req = _make_request(ctx, ToolName.READ_FILE, {"path": "src/app.py", "start_line": 1, "end_line": 1})
    read_res = await registry.invoke(read_req, AgentName.PLANNER, context=ctx)
    assert read_res.status == ToolStatus.SUCCESS
    assert read_res.result["content"] == "print('hello')\n"

    update_req = _make_request(
        ctx,
        ToolName.UPDATE_FILE,
        {"path": "src/app.py", "content": "print('updated')\n"},
    )
    update_res = await registry.invoke(update_req, AgentName.DEVELOPER, context=ctx)
    assert update_res.status == ToolStatus.SUCCESS
    assert fs_manager.read_file("proj-alpha", "src/app.py")["content"] == "print('updated')\n"

    list_req = _make_request(ctx, ToolName.LIST_FILES, {"path": "", "recursive": True})
    list_res = await registry.invoke(list_req, AgentName.REVIEWER, context=ctx)
    assert list_res.status == ToolStatus.SUCCESS
    assert len(persistence.started) == 4
    assert len(persistence.completed) == 4
    assert all(rec["status"] == ToolStatus.SUCCESS for rec in persistence.completed)

    started_events = [e for e in events.events if e["event_type"] == EventType.TOOL_STARTED]
    completed_events = [e for e in events.events if e["event_type"] == EventType.TOOL_COMPLETED]
    assert len(started_events) == 4
    assert len(completed_events) == 4


# ---------------------------------------------------------------------------
# 2. Invalid & Forbidden Infrastructure Tool Names
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_tool",
    ["git_init", "git_push", "export_project", "create_container", "rm_rf", ""],
)
async def test_unknown_and_orchestrator_only_tools_denied(
    fs_manager: FilesystemManager,
    bad_tool: str,
) -> None:
    persistence = FakeToolCallPersistence()
    events = FakeEventPublisher()
    registry = ToolRegistry(
        filesystem_manager=fs_manager,
        tool_call_persistence=persistence,
        event_publisher=events,
    )
    ctx = _make_context(workspace_id="proj-alpha")
    req = _make_request(ctx, bad_tool, {})

    res = await registry.invoke(req, AgentName.DEBUGGER, context=ctx)
    assert res.status == ToolStatus.DENIED
    assert res.error is not None
    assert res.error.code == "UNKNOWN_TOOL"
    assert persistence.completed[0]["status"] == ToolStatus.DENIED
    assert events.events[-1]["event_type"] == EventType.TOOL_FAILED


# ---------------------------------------------------------------------------
# 3. Invalid Arguments Validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "bad_args"),
    [
        (ToolName.CREATE_FILE, {"path": "a.py", "content": "x", "extra_field": True}),
        (ToolName.READ_FILE, {"start_line": 1}),
        (ToolName.READ_FILE, {"path": "a.py", "start_line": 0}),
        (ToolName.EXECUTE_COMMAND, {"command": "pytest", "timeout_seconds": 9999}),
        (ToolName.RUN_TESTS, {"framework": "rspec"}),
        (ToolName.GET_EXECUTION_LOGS, {"limit": 500}),
    ],
)
async def test_invalid_arguments_rejected_with_structured_details(
    fs_manager: FilesystemManager,
    tool_name: ToolName,
    bad_args: dict[str, Any],
) -> None:
    registry = ToolRegistry(filesystem_manager=fs_manager)
    ctx = _make_context(workspace_id="proj-alpha")
    req = _make_request(ctx, tool_name, bad_args)

    res = await registry.invoke(req, AgentName.DEBUGGER, context=ctx)
    assert res.status == ToolStatus.FAILED
    assert res.error is not None
    assert res.error.code == "INVALID_ARGUMENTS"
    assert isinstance(res.error.details, list)
    assert len(res.error.details) >= 1


def test_tool_registry_inspect_helpers() -> None:
    assert CreateFileArgs.model_validate({"path": "a.txt", "content": "hi"}).overwrite is False
    planner_tools = ToolRegistry.list_tools_for_agent(AgentName.PLANNER)
    assert planner_tools == [
        ToolName.GET_EXECUTION_LOGS,
        ToolName.LIST_FILES,
        ToolName.READ_FILE,
    ]
    assert ToolRegistry.is_tool_allowed("developer", "create_file") is True
    assert ToolRegistry.is_tool_allowed("planner", "create_file") is False
    assert ToolRegistry.is_tool_allowed("unknown_role", "read_file") is False


# ---------------------------------------------------------------------------
# 4. Agent Permission Matrix Enforcement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_name", list(AgentName))
async def test_permission_matrix_enforced_for_every_agent(
    fs_manager: FilesystemManager,
    agent_name: AgentName,
) -> None:
    registry = ToolRegistry(filesystem_manager=fs_manager)
    ctx = _make_context(workspace_id="proj-alpha")
    allowed = PERMISSION_MATRIX[agent_name]

    for tool_name in ToolName:
        if tool_name in allowed:
            continue
        req = _make_request(ctx, tool_name, {"path": "x.py"})
        res = await registry.invoke(req, agent_name, context=ctx)
        assert res.status == ToolStatus.DENIED
        assert res.error is not None
        assert res.error.code == "PERMISSION_DENIED"


@pytest.mark.asyncio
async def test_unknown_agent_role_denied_immediately(fs_manager: FilesystemManager) -> None:
    registry = ToolRegistry(filesystem_manager=fs_manager)
    ctx = _make_context(workspace_id="proj-alpha")
    req = _make_request(ctx, ToolName.LIST_FILES, {})

    res = await registry.invoke(req, "superadmin", context=ctx)
    assert res.status == ToolStatus.DENIED
    assert res.error is not None
    assert res.error.code == "UNKNOWN_AGENT"


# ---------------------------------------------------------------------------
# 5. Cross-Project & Task Context Isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_context_isolation_and_path_traversal_denied(fs_manager: FilesystemManager) -> None:
    fs_manager.create_file("proj-beta", "secret.txt", "top-secret-beta")
    registry = ToolRegistry(filesystem_manager=fs_manager)
    ctx = _make_context(workspace_id="proj-alpha", agent_run_id=uuid4())

    # Missing context
    req_no_ctx = _make_request(ctx, ToolName.LIST_FILES, {})
    res_no_ctx = await registry.invoke(req_no_ctx, AgentName.PLANNER, context=None)
    assert res_no_ctx.status == ToolStatus.DENIED
    assert res_no_ctx.error is not None
    assert res_no_ctx.error.code == "INVALID_TASK_CONTEXT"

    # Mismatched task_id
    other_ctx = _make_context(workspace_id="proj-alpha")
    req_bad_task = _make_request(other_ctx, ToolName.LIST_FILES, {})
    res_bad_task = await registry.invoke(req_bad_task, AgentName.PLANNER, context=ctx)
    assert res_bad_task.status == ToolStatus.DENIED
    assert res_bad_task.error is not None
    assert res_bad_task.error.code == "TASK_CONTEXT_MISMATCH"

    # Mismatched agent_run_id
    req_bad_run = _make_request(ctx, ToolName.LIST_FILES, {}, agent_run_id=uuid4())
    res_bad_run = await registry.invoke(req_bad_run, AgentName.PLANNER, context=ctx)
    assert res_bad_run.status == ToolStatus.DENIED
    assert res_bad_run.error is not None
    assert res_bad_run.error.code == "AGENT_RUN_MISMATCH"

    # Invalid workspace_id
    bad_ws_ctx = _make_context(workspace_id="../escape")
    res_bad_ws = await registry.invoke(
        _make_request(bad_ws_ctx, ToolName.LIST_FILES, {}),
        AgentName.PLANNER,
        context=bad_ws_ctx,
    )
    assert res_bad_ws.status == ToolStatus.DENIED
    assert res_bad_ws.error is not None
    assert res_bad_ws.error.code == "INVALID_WORKSPACE"

    # Path traversal across workspaces
    res_traversal = await registry.invoke(
        _make_request(ctx, ToolName.READ_FILE, {"path": "../proj-beta/secret.txt"}),
        AgentName.PLANNER,
        context=ctx,
    )
    assert res_traversal.status == ToolStatus.DENIED
    assert res_traversal.error is not None
    assert res_traversal.error.code == "PATH_TRAVERSAL_DENIED"


@pytest.mark.asyncio
async def test_execution_logs_filters_foreign_task_and_workspace(fs_manager: FilesystemManager) -> None:
    ctx = _make_context(workspace_id="proj-alpha")
    other_task_id = uuid4()
    provider = FakeExecutionLogProvider(
        [
            {
                "execution_id": uuid4(),
                "task_id": ctx.task_id,
                "workspace_id": "proj-alpha",
                "command": "pytest -q",
                "exit_code": 0,
                "stdout": "1 passed",
                "stderr": "",
                "status": "SUCCESS",
                "started_at": datetime.now(UTC),
            },
            {
                "execution_id": uuid4(),
                "task_id": other_task_id,
                "workspace_id": "proj-alpha",
                "command": "pytest secret",
                "exit_code": 0,
                "stdout": "foreign task",
                "stderr": "",
                "status": "SUCCESS",
            },
            {
                "execution_id": uuid4(),
                "task_id": ctx.task_id,
                "workspace_id": "proj-beta",
                "command": "ls",
                "exit_code": 0,
                "stdout": "foreign workspace",
                "stderr": "",
                "status": "SUCCESS",
            },
        ]
    )
    registry = ToolRegistry(filesystem_manager=fs_manager, execution_log_provider=provider)
    res = await registry.invoke(
        _make_request(ctx, ToolName.GET_EXECUTION_LOGS, {"limit": 10}),
        AgentName.PLANNER,
        context=ctx,
    )
    assert res.status == ToolStatus.SUCCESS
    assert len(res.result["logs"]) == 1
    assert res.result["logs"][0]["command"] == "pytest -q"


# ---------------------------------------------------------------------------
# 6. FilesystemManager Internal Directory Exclusions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_filesystem_excludes_internal_deepslate_directory(fs_manager: FilesystemManager) -> None:
    ws_path = fs_manager.get_workspace_path("proj-alpha")
    internal_dir = ws_path / ".deepslate"
    internal_dir.mkdir(exist_ok=True)
    (internal_dir / "checkpoint.json").write_text("{}", encoding="utf-8")
    fs_manager.create_file("proj-alpha", "README.md", "# Alpha\n")

    registry = ToolRegistry(
        filesystem_manager=fs_manager,
        approval_service=FakeApprovalService(ApprovalStatus.APPROVED),
    )
    ctx = _make_context(workspace_id="proj-alpha")

    list_res = await registry.invoke(
        _make_request(ctx, ToolName.LIST_FILES, {"path": "", "recursive": True}),
        AgentName.PLANNER,
        context=ctx,
    )
    assert list_res.status == ToolStatus.SUCCESS
    listed_paths = [entry["path"] for entry in list_res.result["entries"]]
    assert "README.md" in listed_paths
    assert not any(".deepslate" in p for p in listed_paths)

    delete_internal = await registry.invoke(
        _make_request(ctx, ToolName.DELETE_FILE, {"path": ".deepslate/checkpoint.json"}),
        AgentName.DEVELOPER,
        context=ctx,
    )
    assert delete_internal.status == ToolStatus.DENIED
    assert delete_internal.error is not None
    assert delete_internal.error.code == "PERMISSION_DENIED"


# ---------------------------------------------------------------------------
# 7. TerminalManager Integration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_terminal_manager_disallowed_command_rejected(fs_manager: FilesystemManager) -> None:
    fake_docker = SimpleNamespace(
        validate_project_id=fs_manager._validate_workspace_id,
        get_container_by_project=lambda _pid: None,
    )
    terminal = TerminalManager(filesystem_manager=fs_manager, docker_manager=fake_docker)
    registry = ToolRegistry(filesystem_manager=fs_manager, terminal_manager=terminal)
    ctx = _make_context(workspace_id="proj-alpha")

    res = await registry.invoke(
        _make_request(ctx, ToolName.EXECUTE_COMMAND, {"command": "curl", "args": ["https://example.com"]}),
        AgentName.DEVELOPER,
        context=ctx,
    )
    assert res.status == ToolStatus.DENIED
    assert res.error is not None
    assert res.error.code == "COMMAND_NOT_ALLOWED"


@pytest.mark.asyncio
async def test_execute_command_streams_output_and_reports_nonzero_exit(
    fs_manager: FilesystemManager,
) -> None:
    events = FakeEventPublisher()
    ok_term = FakeTerminalManager(
        fs_manager,
        stdout="hello stdout",
        stderr="",
        exit_code=0,
        stream_chunks=[("stdout", "hello stdout")],
    )
    registry = ToolRegistry(
        filesystem_manager=fs_manager,
        terminal_manager=ok_term,  # type: ignore[arg-type]
        event_publisher=events,
    )
    ctx = _make_context(workspace_id="proj-alpha", default_timeout_seconds=30)

    ok_res = await registry.invoke(
        _make_request(
            ctx,
            ToolName.EXECUTE_COMMAND,
            {"command": "python", "args": ["-V"], "timeout_seconds": 60},
        ),
        AgentName.DEVELOPER,
        context=ctx,
    )
    assert ok_res.status == ToolStatus.SUCCESS
    assert ok_res.result["exit_code"] == 0
    assert ok_res.result["stdout"] == "hello stdout"
    # Timeout capped by context.default_timeout_seconds
    assert ok_term.requests[0].timeout_seconds == 30
    assert any(e["event_type"] == EventType.EXECUTION_STDOUT for e in events.events)

    fail_term = FakeTerminalManager(
        fs_manager,
        stdout="",
        stderr="SyntaxError: invalid syntax",
        exit_code=1,
        status="FAILED",
    )
    fail_registry = ToolRegistry(filesystem_manager=fs_manager, terminal_manager=fail_term)  # type: ignore[arg-type]
    fail_res = await fail_registry.invoke(
        _make_request(ctx, ToolName.EXECUTE_COMMAND, {"command": "pytest"}),
        AgentName.TESTER,
        context=ctx,
    )
    assert fail_res.status == ToolStatus.FAILED
    assert fail_res.error is not None
    assert fail_res.error.code == "COMMAND_FAILED"
    assert fail_res.result["exit_code"] == 1


# ---------------------------------------------------------------------------
# 8. TestingManager Integration (Parsed Counts + Unknown Counts = None)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_tests_real_testing_manager_parsed_and_unparseable(
    fs_manager: FilesystemManager,
) -> None:
    fs_manager.create_file("proj-alpha", "pyproject.toml", "[project]\nname='alpha'\n")
    fs_manager.create_file("proj-alpha", "tests/test_sample.py", "def test_ok(): assert True\n")

    events = FakeEventPublisher()
    parsed_term = FakeTerminalManager(
        fs_manager,
        stdout="2 passed, 1 skipped in 0.14s\n",
        exit_code=0,
        status="SUCCESS",
    )
    testing = TestingManager(filesystem_manager=fs_manager, terminal_manager=parsed_term)  # type: ignore[arg-type]
    registry = ToolRegistry(
        filesystem_manager=fs_manager,
        terminal_manager=parsed_term,  # type: ignore[arg-type]
        testing_manager=testing,
        event_publisher=events,
    )
    ctx = _make_context(workspace_id="proj-alpha")

    res = await registry.invoke(
        _make_request(ctx, ToolName.RUN_TESTS, {"framework": "pytest"}),
        AgentName.TESTER,
        context=ctx,
    )
    assert res.status == ToolStatus.SUCCESS
    assert res.result["status"] == "PASSED"
    assert res.result["counts_known"] is True
    assert res.result["passed"] == 2
    assert res.result["failed"] == 0
    assert res.result["skipped"] == 1
    assert res.result["total"] == 3
    assert any(e["event_type"] == EventType.TEST_STARTED for e in events.events)
    assert any(e["event_type"] == EventType.TEST_COMPLETED for e in events.events)

    # Normal test failures still yield ToolStatus.SUCCESS with payload status == FAILED
    failed_tests_term = FakeTerminalManager(
        fs_manager,
        stdout="FAILED tests/test_sample.py::test_fail - AssertionError\n1 failed, 1 passed in 0.2s\n",
        exit_code=1,
        status="FAILED",
    )
    testing_failed = TestingManager(filesystem_manager=fs_manager, terminal_manager=failed_tests_term)  # type: ignore[arg-type]
    registry_failed = ToolRegistry(filesystem_manager=fs_manager, testing_manager=testing_failed)
    failed_res = await registry_failed.invoke(
        _make_request(ctx, ToolName.RUN_TESTS, {"framework": "pytest"}),
        AgentName.TESTER,
        context=ctx,
    )
    assert failed_res.status == ToolStatus.SUCCESS
    assert failed_res.result["status"] == "FAILED"
    assert failed_res.result["failed"] == 1
    assert failed_res.result["passed"] == 1

    # Unparseable test output must preserve None counts (never fabricated zeros)
    unparseable_term = FakeTerminalManager(
        fs_manager,
        stdout="weird output without pytest summary\n",
        exit_code=1,
        status="FAILED",
    )
    testing_unparseable = TestingManager(filesystem_manager=fs_manager, terminal_manager=unparseable_term)  # type: ignore[arg-type]
    registry_unparseable = ToolRegistry(filesystem_manager=fs_manager, testing_manager=testing_unparseable)
    unparse_res = await registry_unparseable.invoke(
        _make_request(ctx, ToolName.RUN_TESTS, {"framework": "pytest"}),
        AgentName.DEBUGGER,
        context=ctx,
    )
    assert unparse_res.status == ToolStatus.SUCCESS
    assert unparse_res.result["counts_known"] is False
    assert unparse_res.result["passed"] is None
    assert unparse_res.result["failed"] is None
    assert unparse_res.result["skipped"] is None
    assert unparse_res.result["total"] is None


# ---------------------------------------------------------------------------
# 9. Approval Enforcement for Destructive File Deletion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_file_approval_approved_rejected_and_fail_closed(
    fs_manager: FilesystemManager,
) -> None:
    fs_manager.create_file("proj-alpha", "old.py", "x = 1\n")
    ctx = _make_context(workspace_id="proj-alpha")

    # Missing ApprovalService fails closed without deleting the file
    no_approval_registry = ToolRegistry(filesystem_manager=fs_manager)
    res_no_svc = await no_approval_registry.invoke(
        _make_request(ctx, ToolName.DELETE_FILE, {"path": "old.py"}),
        AgentName.DEVELOPER,
        context=ctx,
    )
    assert res_no_svc.status == ToolStatus.DENIED
    assert res_no_svc.error is not None
    assert res_no_svc.error.code == "APPROVAL_SERVICE_UNAVAILABLE"
    assert (fs_manager.get_workspace_path("proj-alpha") / "old.py").exists()

    # Rejected approval preserves file
    rejected_svc = FakeApprovalService(ApprovalStatus.REJECTED, comment="Keep old.py")
    rejected_registry = ToolRegistry(
        filesystem_manager=fs_manager,
        approval_service=rejected_svc,
    )
    res_rejected = await rejected_registry.invoke(
        _make_request(ctx, ToolName.DELETE_FILE, {"path": "old.py"}),
        AgentName.DEVELOPER,
        context=ctx,
    )
    assert res_rejected.status == ToolStatus.DENIED
    assert res_rejected.error is not None
    assert res_rejected.error.code == "APPROVAL_DENIED"
    assert (fs_manager.get_workspace_path("proj-alpha") / "old.py").exists()

    # Missing file fails BEFORE requesting human approval
    approved_svc = FakeApprovalService(ApprovalStatus.APPROVED)
    persistence = FakeToolCallPersistence()
    approved_registry = ToolRegistry(
        filesystem_manager=fs_manager,
        approval_service=approved_svc,
        tool_call_persistence=persistence,
    )
    res_missing = await approved_registry.invoke(
        _make_request(ctx, ToolName.DELETE_FILE, {"path": "does_not_exist.py"}),
        AgentName.DEVELOPER,
        context=ctx,
    )
    assert res_missing.status == ToolStatus.FAILED
    assert res_missing.error is not None
    assert res_missing.error.code == "NOT_FOUND"
    assert len(approved_svc.calls) == 0

    # Approved deletion removes file and transitions awaiting_approval -> completed
    delete_req = _make_request(ctx, ToolName.DELETE_FILE, {"path": "old.py"})
    res_approved = await approved_registry.invoke(delete_req, AgentName.DEVELOPER, context=ctx)
    assert res_approved.status == ToolStatus.SUCCESS
    assert not (fs_manager.get_workspace_path("proj-alpha") / "old.py").exists()
    assert delete_req.call_id in persistence.awaiting_approval
    assert len(approved_svc.calls) == 1


# ---------------------------------------------------------------------------
# 10. Missing Dependency Handling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_manager_dependencies_return_structured_failures(
    fs_manager: FilesystemManager,
) -> None:
    ctx = _make_context(workspace_id="proj-alpha")

    empty_registry = ToolRegistry()
    fs_res = await empty_registry.invoke(
        _make_request(ctx, ToolName.CREATE_FILE, {"path": "a.py", "content": "x"}),
        AgentName.DEVELOPER,
        context=ctx,
    )
    assert fs_res.status == ToolStatus.FAILED
    assert fs_res.error is not None
    assert fs_res.error.code == "FILESYSTEM_UNAVAILABLE"

    fs_only = ToolRegistry(filesystem_manager=fs_manager)
    term_res = await fs_only.invoke(
        _make_request(ctx, ToolName.EXECUTE_COMMAND, {"command": "pytest"}),
        AgentName.TESTER,
        context=ctx,
    )
    assert term_res.status == ToolStatus.FAILED
    assert term_res.error is not None
    assert term_res.error.code == "TERMINAL_UNAVAILABLE"

    test_res = await fs_only.invoke(
        _make_request(ctx, ToolName.RUN_TESTS, {}),
        AgentName.TESTER,
        context=ctx,
    )
    assert test_res.status == ToolStatus.FAILED
    assert test_res.error is not None
    assert test_res.error.code == "TESTING_UNAVAILABLE"

    logs_res = await fs_only.invoke(
        _make_request(ctx, ToolName.GET_EXECUTION_LOGS, {}),
        AgentName.PLANNER,
        context=ctx,
    )
    assert logs_res.status == ToolStatus.FAILED
    assert logs_res.error is not None
    assert logs_res.error.code == "EXECUTION_LOG_SERVICE_UNAVAILABLE"


# ---------------------------------------------------------------------------
# 11. Timeout & Cancellation Handling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_timeouts_and_cancellation_handling(fs_manager: FilesystemManager) -> None:
    ctx = _make_context(workspace_id="proj-alpha")

    # Execution timeout from TerminalManager result
    timed_out_term = FakeTerminalManager(
        fs_manager,
        stdout="partial",
        stderr="timed out",
        exit_code=-1,
        status="TIMEOUT",
        timed_out=True,
    )
    reg_timeout = ToolRegistry(filesystem_manager=fs_manager, terminal_manager=timed_out_term)  # type: ignore[arg-type]
    exec_timeout_res = await reg_timeout.invoke(
        _make_request(ctx, ToolName.EXECUTE_COMMAND, {"command": "pytest"}),
        AgentName.TESTER,
        context=ctx,
    )
    assert exec_timeout_res.status == ToolStatus.FAILED
    assert exec_timeout_res.error is not None
    assert exec_timeout_res.error.code == "EXECUTION_TIMEOUT"
    assert exec_timeout_res.result["timed_out"] is True

    # Test timeout via TestingManager
    fs_manager.create_file("proj-alpha", "pyproject.toml", "[project]\nname='alpha'\n")
    testing_timeout = TestingManager(filesystem_manager=fs_manager, terminal_manager=timed_out_term)  # type: ignore[arg-type]
    reg_test_timeout = ToolRegistry(filesystem_manager=fs_manager, testing_manager=testing_timeout)
    test_timeout_res = await reg_test_timeout.invoke(
        _make_request(ctx, ToolName.RUN_TESTS, {"framework": "pytest"}),
        AgentName.TESTER,
        context=ctx,
    )
    assert test_timeout_res.status == ToolStatus.FAILED
    assert test_timeout_res.error is not None
    assert test_timeout_res.error.code == "TEST_TIMEOUT"
    assert test_timeout_res.result["counts_known"] is False
    assert test_timeout_res.result["passed"] is None

    # Pre-invocation CancellationChecker cancellation
    reg_cancelled = ToolRegistry(
        filesystem_manager=fs_manager,
        cancellation_checker=FakeCancellationChecker({ctx.task_id}),
    )
    cancel_res = await reg_cancelled.invoke(
        _make_request(ctx, ToolName.LIST_FILES, {}),
        AgentName.PLANNER,
        context=ctx,
    )
    assert cancel_res.status == ToolStatus.DENIED
    assert cancel_res.error is not None
    assert cancel_res.error.code == "TASK_CANCELLED"

    # In-flight asyncio.CancelledError records failure and re-raises
    persistence = FakeToolCallPersistence()
    slow_term = FakeTerminalManager(fs_manager, delay_seconds=1.0)
    reg_inflight = ToolRegistry(
        filesystem_manager=fs_manager,
        terminal_manager=slow_term,  # type: ignore[arg-type]
        tool_call_persistence=persistence,
    )
    task = asyncio.create_task(
        reg_inflight.invoke(
            _make_request(ctx, ToolName.EXECUTE_COMMAND, {"command": "pytest"}),
            AgentName.TESTER,
            context=ctx,
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert persistence.completed[-1]["error"]["code"] == "TASK_CANCELLED"


# ---------------------------------------------------------------------------
# 12. Structured Error Mapping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_domain_and_unexpected_errors_mapped_cleanly(fs_manager: FilesystemManager) -> None:
    ctx = _make_context(workspace_id="proj-alpha")

    missing_container_term = FakeTerminalManager(
        fs_manager,
        raise_exc=ContainerNotFoundError("Container missing", details={"project_id": "proj-alpha"}),
    )
    reg_container = ToolRegistry(
        filesystem_manager=fs_manager,
        terminal_manager=missing_container_term,  # type: ignore[arg-type]
    )
    res_ctr = await reg_container.invoke(
        _make_request(ctx, ToolName.EXECUTE_COMMAND, {"command": "pytest"}),
        AgentName.TESTER,
        context=ctx,
    )
    assert res_ctr.status == ToolStatus.FAILED
    assert res_ctr.error is not None
    assert res_ctr.error.code == "CONTAINER_NOT_FOUND"

    boom_term = FakeTerminalManager(fs_manager, raise_exc=RuntimeError("boom GEMINI_API_KEY=secret_value_123"))
    reg_boom = ToolRegistry(filesystem_manager=fs_manager, terminal_manager=boom_term)  # type: ignore[arg-type]
    res_boom = await reg_boom.invoke(
        _make_request(ctx, ToolName.EXECUTE_COMMAND, {"command": "pytest"}),
        AgentName.TESTER,
        context=ctx,
    )
    assert res_boom.status == ToolStatus.FAILED
    assert res_boom.error is not None
    assert res_boom.error.code == "TOOL_EXECUTION_ERROR"
    assert "secret_value_123" not in res_boom.error.message
    assert "[REDACTED]" in res_boom.error.message


# ---------------------------------------------------------------------------
# 13. Secret Protection & Output Bounding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_secret_redaction_and_output_truncation(fs_manager: FilesystemManager) -> None:
    secret_env = (
        "GEMINI_API_KEY=AIzaSyDummyKeyValue1234567890\n"
        "GROQ_API_KEY=gsk_DummyGroqSecretValue1234567890\n"
        "JWT_SECRET_KEY=super_jwt_secret\n"
        "AUTH=Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9_payload\n"
    )
    fs_manager.create_file("proj-alpha", ".env.example", secret_env)
    events = FakeEventPublisher()
    log_provider = FakeExecutionLogProvider(
        [
            {
                "execution_id": uuid4(),
                "task_id": None,
                "workspace_id": "proj-alpha",
                "command": "env GEMINI_API_KEY=AIzaSyDummyKeyValue1234567890",
                "exit_code": 0,
                "stdout": "sk-proj1234567890abcdefghijklmnop " + ("A" * 300),
                "stderr": "",
                "status": "SUCCESS",
            }
        ]
    )
    term = FakeTerminalManager(
        fs_manager,
        stdout="GEMINI_API_KEY=AIzaSyDummyKeyValue1234567890 " + ("X" * 300),
        stderr="GROQ_API_KEY=gsk_DummyGroqSecretValue1234567890",
        stream_chunks=[("stdout", "Bearer abcdefghijklmnop1234567890")],
    )
    registry = ToolRegistry(
        filesystem_manager=fs_manager,
        terminal_manager=term,  # type: ignore[arg-type]
        event_publisher=events,
        execution_log_provider=log_provider,
        max_output_chars=120,
    )
    ctx = _make_context(workspace_id="proj-alpha")

    read_res = await registry.invoke(
        _make_request(ctx, ToolName.READ_FILE, {"path": ".env.example"}),
        AgentName.PLANNER,
        context=ctx,
    )
    assert "AIzaSyDummyKeyValue" not in read_res.result["content"]
    assert "super_jwt_secret" not in read_res.result["content"]
    assert "[REDACTED]" in read_res.result["content"]

    exec_res = await registry.invoke(
        _make_request(ctx, ToolName.EXECUTE_COMMAND, {"command": "pytest"}),
        AgentName.TESTER,
        context=ctx,
    )
    assert "AIzaSyDummyKeyValue" not in exec_res.result["stdout"]
    assert "DummyGroqSecretValue" not in exec_res.result["stderr"]
    assert "truncated at 120 chars" in exec_res.result["stdout"]
    stream_events = [e for e in events.events if e["event_type"] == EventType.EXECUTION_STDOUT]
    assert "abcdefghijklmnop1234567890" not in stream_events[0]["data"]["chunk"]

    logs_res = await registry.invoke(
        _make_request(ctx, ToolName.GET_EXECUTION_LOGS, {"limit": 5}),
        AgentName.PLANNER,
        context=ctx,
    )
    assert "AIzaSyDummyKeyValue" not in logs_res.result["logs"][0]["command"]
    assert "sk-proj1234567890" not in logs_res.result["logs"][0]["stdout"]
    assert "truncated at 120 chars" in logs_res.result["logs"][0]["stdout"]


# ---------------------------------------------------------------------------
# 14. Concurrent Multi-Workspace Async Execution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_multi_workspace_tool_invocations(fs_manager: FilesystemManager) -> None:
    term = FakeTerminalManager(fs_manager, stdout="ok", exit_code=0)
    registry = ToolRegistry(
        filesystem_manager=fs_manager,
        terminal_manager=term,  # type: ignore[arg-type]
    )
    ctx_alpha = _make_context(workspace_id="proj-alpha")
    ctx_beta = _make_context(workspace_id="proj-beta")

    responses = await asyncio.gather(
        registry.invoke(
            _make_request(ctx_alpha, ToolName.CREATE_FILE, {"path": "main.py", "content": "ALPHA=1\n"}),
            AgentName.DEVELOPER,
            context=ctx_alpha,
        ),
        registry.invoke(
            _make_request(ctx_beta, ToolName.CREATE_FILE, {"path": "main.py", "content": "BETA=2\n"}),
            AgentName.DEVELOPER,
            context=ctx_beta,
        ),
        registry.invoke(
            _make_request(ctx_alpha, ToolName.EXECUTE_COMMAND, {"command": "python", "args": ["--version"]}),
            AgentName.TESTER,
            context=ctx_alpha,
        ),
        registry.invoke(
            _make_request(ctx_beta, ToolName.EXECUTE_COMMAND, {"command": "python", "args": ["--version"]}),
            AgentName.TESTER,
            context=ctx_beta,
        ),
    )

    assert all(r.status == ToolStatus.SUCCESS for r in responses)
    assert fs_manager.read_file("proj-alpha", "main.py")["content"] == "ALPHA=1\n"
    assert fs_manager.read_file("proj-beta", "main.py")["content"] == "BETA=2\n"


def test_reconciled_tool_definitions_permissions_and_recursive_redaction() -> None:
    from pydantic import ValidationError
    from backend.tools import (
        PermissionLevel,
        REDACTED_PLACEHOLDER,
        ToolDefinition,
        redact_secrets,
    )
    from backend.tools.permissions import PermissionPolicy

    all_defs = ToolRegistry.list_tools()
    assert len(all_defs) == 8
    assert all(isinstance(d, ToolDefinition) for d in all_defs)
    by_name = {d.name: d for d in all_defs}
    assert by_name["delete_file"].permission_level == PermissionLevel.DESTRUCTIVE
    assert by_name["execute_command"].permission_level == PermissionLevel.EXECUTE
    assert len(ToolRegistry.list_tools(AgentName.PLANNER)) == 3

    # Decision #3: Request-supplied approved=True boolean is rejected (extra="forbid")
    with pytest.raises(ValidationError):
        ToolRequest(
            task_id=uuid4(),
            agent_run_id=uuid4(),
            tool_name=ToolName.DELETE_FILE,
            arguments={"path": "x.py"},
            reason="Should reject untrusted approval flag",
            approved=True,  # type: ignore[call-arg]
        )

    # PermissionPolicy never allows destructive tools without ApprovalService confirmation
    policy = PermissionPolicy()
    decision = policy.evaluate(
        ToolName.DELETE_FILE.value,
        PermissionLevel.DESTRUCTIVE,
        agent_name=AgentName.DEVELOPER,
    )
    assert decision.allowed is False
    assert decision.requires_approval is True

    # Decision #2: Recursive secret redaction preserves structure while masking secrets
    nested = {
        "api_key": "secret-123",
        "payload": {
            "auth": "Bearer super_secret_bearer_token_value",
            "nested_list": ["GEMINI_API_KEY=AIzaSyDummyKeyValue1234567890", "safe"],
        },
    }
    redacted = redact_secrets(nested)
    assert redacted["api_key"] == REDACTED_PLACEHOLDER
    assert "super_secret_bearer_token_value" not in redacted["payload"]["auth"]
    assert "AIzaSyDummyKeyValue" not in redacted["payload"]["nested_list"][0]
    assert redacted["payload"]["nested_list"][1] == "safe"
