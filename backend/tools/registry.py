"""Server-side Tool Registry bridging DEEPSLATE AI agents to Phase 1-4 execution tools.

Enforces ``API_CONTRACTS.md`` Section 8 permissions, strict Pydantic argument
validation, task/workspace isolation, fail-closed human approval gates, event
publishing, audit persistence, and output sanitization. Keeps ``GitManager``,
``ExportManager``, and ``DockerManager`` under trusted orchestrator control
rather than exposing them directly to AI agents.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import time
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from backend.schemas.common import (
    AgentName,
    ApprovalStatus,
    ErrorDetail,
    EventType,
    ToolName,
    ToolStatus,
)
from backend.tools.docker_manager import (
    DEFAULT_EXECUTION_TIMEOUT_SECONDS,
    MAX_EXECUTION_TIMEOUT_SECONDS,
    DockerManagerError,
)
from backend.tools.filesystem import (
    FilesystemError,
    FilesystemManager,
    WorkspaceFileNotFoundError,
)
from backend.tools.terminal import (
    ExecutionRequest,
    TerminalError,
    TerminalManager,
)
from backend.tools.permissions import PermissionLevel
from backend.tools.redaction import redact_secrets, redact_string
from backend.tools.testing import (
    TestFramework,
    TestingError,
    TestingManager,
    TestReport,
    TestStatus,
)
from backend.tools.redaction import redact_secrets, redact_string
from backend.tools.workspace_lifecycle import (
    WorkspaceExecutionGuard,
    WorkspaceLifecycleError,
)

DEFAULT_MAX_TOOL_OUTPUT_CHARS = 65_536
DEFAULT_PREVIEW_VALUE_CHARS = 200


# ---------------------------------------------------------------------------
# Contracts: ToolRequest, ToolResponse, Task Context, and Argument Schemas
# ---------------------------------------------------------------------------


class ToolRequest(BaseModel):
    """Contracted AI agent tool invocation request (API_CONTRACTS.md Section 9)."""

    model_config = ConfigDict(extra="forbid")

    call_id: UUID = Field(default_factory=uuid4)
    task_id: UUID
    agent_run_id: UUID
    tool_name: ToolName | str
    arguments: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(min_length=1, max_length=500)


class ToolResponse(BaseModel):
    """Contracted tool execution outcome returned to agents (API_CONTRACTS.md Section 9)."""

    call_id: UUID
    status: ToolStatus
    result: dict[str, Any] = Field(default_factory=dict)
    error: ErrorDetail | None = None
    duration_ms: int = Field(default=0, ge=0)


class ToolTaskContext(BaseModel):
    """Server-side authoritative task and workspace binding supplied by the orchestrator."""

    model_config = ConfigDict(extra="forbid")

    task_id: UUID
    project_id: UUID
    workspace_id: str = Field(min_length=1, max_length=128)
    agent_run_id: UUID | None = None
    default_timeout_seconds: int = Field(
        default=DEFAULT_EXECUTION_TIMEOUT_SECONDS,
        ge=1,
        le=MAX_EXECUTION_TIMEOUT_SECONDS,
    )


class ApprovalDecision(BaseModel):
    """Result returned by an injected :class:`ApprovalService`."""

    approval_id: UUID
    status: ApprovalStatus
    comment: str | None = None


class CreateFileArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1)
    content: str
    overwrite: bool = False


class ReadFileArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1)
    start_line: int | None = Field(default=None, ge=1)
    end_line: int | None = Field(default=None, ge=1)


class UpdateFileArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1)
    content: str


class ListFilesArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = ""
    recursive: bool = True


class DeleteFileArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1)


class ExecuteCommandArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command: str = Field(min_length=1, max_length=128)
    args: list[str] = Field(default_factory=list)
    working_dir: str = "."
    timeout_seconds: int = Field(
        default=DEFAULT_EXECUTION_TIMEOUT_SECONDS,
        ge=1,
        le=MAX_EXECUTION_TIMEOUT_SECONDS,
    )


class RunTestsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    framework: Literal["pytest", "npm_test", "auto"] = "auto"
    target: str | None = None
    timeout_seconds: int = Field(
        default=DEFAULT_EXECUTION_TIMEOUT_SECONDS,
        ge=1,
        le=MAX_EXECUTION_TIMEOUT_SECONDS,
    )


class GetExecutionLogsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    execution_id: UUID | None = None
    limit: int = Field(default=10, ge=1, le=100)


class ToolDefinition(BaseModel):
    """Public metadata and JSON schema describing an authorized contracted tool."""

    name: str
    description: str
    permission_level: PermissionLevel
    input_schema: dict[str, Any]


_TOOL_DESCRIPTIONS: dict[ToolName, str] = {
    ToolName.CREATE_FILE: "Create a new file inside the isolated project workspace.",
    ToolName.READ_FILE: "Read file contents (optionally by 1-based line range) from the workspace.",
    ToolName.UPDATE_FILE: "Replace contents of an existing file inside the workspace.",
    ToolName.LIST_FILES: "List files and directories in the workspace (excluding .deepslate).",
    ToolName.DELETE_FILE: "Delete an existing file (requires human approval via ApprovalService).",
    ToolName.EXECUTE_COMMAND: "Execute an allowlisted command inside the isolated Docker sandbox.",
    ToolName.RUN_TESTS: "Run project tests inside the isolated Docker sandbox and return structured results.",
    ToolName.GET_EXECUTION_LOGS: "Retrieve sanitized command and test execution logs for the task.",
}

_TOOL_PERMISSION_LEVELS: dict[ToolName, PermissionLevel] = {
    ToolName.CREATE_FILE: PermissionLevel.WRITE,
    ToolName.READ_FILE: PermissionLevel.READ,
    ToolName.UPDATE_FILE: PermissionLevel.WRITE,
    ToolName.LIST_FILES: PermissionLevel.READ,
    ToolName.DELETE_FILE: PermissionLevel.DESTRUCTIVE,
    ToolName.EXECUTE_COMMAND: PermissionLevel.EXECUTE,
    ToolName.RUN_TESTS: PermissionLevel.EXECUTE,
    ToolName.GET_EXECUTION_LOGS: PermissionLevel.READ,
}


_TOOL_ARGUMENT_SCHEMAS: dict[ToolName, type[BaseModel]] = {
    ToolName.CREATE_FILE: CreateFileArgs,
    ToolName.READ_FILE: ReadFileArgs,
    ToolName.UPDATE_FILE: UpdateFileArgs,
    ToolName.LIST_FILES: ListFilesArgs,
    ToolName.DELETE_FILE: DeleteFileArgs,
    ToolName.EXECUTE_COMMAND: ExecuteCommandArgs,
    ToolName.RUN_TESTS: RunTestsArgs,
    ToolName.GET_EXECUTION_LOGS: GetExecutionLogsArgs,
}


# ---------------------------------------------------------------------------
# Server-side Agent Permission Matrix (API_CONTRACTS.md Section 8.2)
# ---------------------------------------------------------------------------


PERMISSION_MATRIX: dict[AgentName, frozenset[ToolName]] = {
    AgentName.PLANNER: frozenset(
        {
            ToolName.READ_FILE,
            ToolName.LIST_FILES,
            ToolName.GET_EXECUTION_LOGS,
        }
    ),
    AgentName.ARCHITECT: frozenset(
        {
            ToolName.READ_FILE,
            ToolName.LIST_FILES,
            ToolName.GET_EXECUTION_LOGS,
        }
    ),
    AgentName.DEVELOPER: frozenset(
        {
            ToolName.READ_FILE,
            ToolName.LIST_FILES,
            ToolName.CREATE_FILE,
            ToolName.UPDATE_FILE,
            ToolName.DELETE_FILE,
            ToolName.EXECUTE_COMMAND,
            ToolName.GET_EXECUTION_LOGS,
        }
    ),
    AgentName.TESTER: frozenset(
        {
            ToolName.READ_FILE,
            ToolName.LIST_FILES,
            ToolName.EXECUTE_COMMAND,
            ToolName.RUN_TESTS,
            ToolName.GET_EXECUTION_LOGS,
        }
    ),
    AgentName.DEBUGGER: frozenset(
        {
            ToolName.READ_FILE,
            ToolName.LIST_FILES,
            ToolName.CREATE_FILE,
            ToolName.UPDATE_FILE,
            ToolName.DELETE_FILE,
            ToolName.EXECUTE_COMMAND,
            ToolName.RUN_TESTS,
            ToolName.GET_EXECUTION_LOGS,
        }
    ),
    AgentName.REVIEWER: frozenset(
        {
            ToolName.READ_FILE,
            ToolName.LIST_FILES,
            ToolName.GET_EXECUTION_LOGS,
        }
    ),
}


# ---------------------------------------------------------------------------
# Dependency Injection Protocols (for Aman's DB/Events & Kartik's Orchestrator)
# ---------------------------------------------------------------------------


@runtime_checkable
class ToolCallPersistence(Protocol):
    """Persists tool_calls audit records across lifecycle transitions."""

    async def record_started(
        self,
        *,
        call_id: UUID,
        task_id: UUID,
        agent_run_id: UUID,
        tool_name: str,
        arguments: dict[str, Any],
        reason: str,
    ) -> None: ...

    async def record_awaiting_approval(self, *, call_id: UUID) -> None: ...

    async def record_completed(
        self,
        *,
        call_id: UUID,
        status: ToolStatus,
        result: dict[str, Any] | None,
        error: dict[str, Any] | None,
        duration_ms: int,
    ) -> None: ...


@runtime_checkable
class ApprovalService(Protocol):
    """Creates human approval gates and suspends until resolved."""

    async def request_approval(
        self,
        *,
        task_id: UUID,
        agent_run_id: UUID,
        tool_call_id: UUID,
        action_type: str,
        summary: str,
        arguments: dict[str, Any],
    ) -> ApprovalDecision: ...


@runtime_checkable
class EventPublisher(Protocol):
    """Persists task_events and broadcasts WebSocket event envelopes."""

    async def publish(
        self,
        *,
        task_id: UUID,
        event_type: EventType,
        data: dict[str, Any],
    ) -> None: ...


@runtime_checkable
class ExecutionLogProvider(Protocol):
    """Queries persisted command/test execution logs scoped to a task."""

    async def get_logs(
        self,
        *,
        task_id: UUID,
        workspace_id: str,
        execution_id: UUID | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]: ...


@runtime_checkable
class CancellationChecker(Protocol):
    """Reports whether cancellation has been requested for a task."""

    async def is_cancelled(self, task_id: UUID) -> bool: ...


class ToolRegistryError(Exception):
    """Base exception raised on internal ToolRegistry configuration misuse."""

    def __init__(self, message: str, *, code: str = "TOOL_REGISTRY_ERROR") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ToolRegistry:
    """Authoritative server-side dispatcher for the 8 contracted DEEPSLATE AI tools."""

    def __init__(
        self,
        *,
        filesystem_manager: FilesystemManager | None = None,
        terminal_manager: TerminalManager | None = None,
        testing_manager: TestingManager | None = None,
        tool_call_persistence: ToolCallPersistence | None = None,
        approval_service: ApprovalService | None = None,
        event_publisher: EventPublisher | None = None,
        execution_log_provider: ExecutionLogProvider | None = None,
        cancellation_checker: CancellationChecker | None = None,
        workspace_guard: WorkspaceExecutionGuard | None = None,
        max_output_chars: int = DEFAULT_MAX_TOOL_OUTPUT_CHARS,
    ) -> None:
        if max_output_chars <= 0:
            raise ValueError("max_output_chars must be positive")

        self.filesystem_manager = filesystem_manager
        self.terminal_manager = terminal_manager
        self.testing_manager = testing_manager
        self.tool_call_persistence = tool_call_persistence
        self.approval_service = approval_service
        self.event_publisher = event_publisher
        self.execution_log_provider = execution_log_provider
        self.cancellation_checker = cancellation_checker
        self.workspace_guard = workspace_guard
        self.max_output_chars = max_output_chars

    # ------------------------------------------------------------------
    # Public inspection & validation helpers
    # ------------------------------------------------------------------

    @staticmethod
    def list_tools_for_agent(agent_name: AgentName | str) -> list[ToolName]:
        """Return the sorted list of tools authorized for ``agent_name``."""
        resolved_agent = _coerce_agent_name(agent_name)
        return sorted(PERMISSION_MATRIX[resolved_agent], key=lambda t: t.value)

    @staticmethod
    def list_tools(agent_name: AgentName | str | None = None) -> list[ToolDefinition]:
        """Return ``ToolDefinition`` schemas for all contracted tools or a specific agent."""
        allowed = (
            PERMISSION_MATRIX[_coerce_agent_name(agent_name)]
            if agent_name is not None
            else frozenset(ToolName)
        )
        return [
            ToolDefinition(
                name=tool_name.value,
                description=_TOOL_DESCRIPTIONS[tool_name],
                permission_level=_TOOL_PERMISSION_LEVELS[tool_name],
                input_schema=_TOOL_ARGUMENT_SCHEMAS[tool_name].model_json_schema(),
            )
            for tool_name in sorted(allowed, key=lambda t: t.value)
        ]

    @staticmethod
    def is_tool_allowed(agent_name: AgentName | str, tool_name: ToolName | str) -> bool:
        """Return ``True`` if ``agent_name`` is permitted to invoke ``tool_name``."""
        try:
            resolved_agent = _coerce_agent_name(agent_name)
            resolved_tool = _coerce_tool_name(tool_name)
        except ValueError:
            return False
        return resolved_tool in PERMISSION_MATRIX[resolved_agent]

    @staticmethod
    def validate_tool_arguments(tool_name: ToolName, arguments: dict[str, Any]) -> BaseModel:
        """Validate ``arguments`` strictly against the schema for ``tool_name``."""
        schema_cls = _TOOL_ARGUMENT_SCHEMAS[tool_name]
        return schema_cls.model_validate(arguments)

    # ------------------------------------------------------------------
    # Primary async invocation pipeline (API_CONTRACTS.md Section 8.1)
    # ------------------------------------------------------------------

    async def invoke(
        self,
        request: ToolRequest,
        agent_name: AgentName | str,
        *,
        context: ToolTaskContext | None = None,
    ) -> ToolResponse:
        """Validate, authorize, execute, audit, and return a structured :class:`ToolResponse`."""
        start_mono = time.monotonic()
        raw_tool_name = (
            request.tool_name.value
            if isinstance(request.tool_name, ToolName)
            else str(request.tool_name)
        )

        # Fail closed if server-side task/workspace binding is missing or mismatched.
        if context is None:
            return self._immediate_error(
                call_id=request.call_id,
                status=ToolStatus.DENIED,
                code="INVALID_TASK_CONTEXT",
                message="Authoritative server-side ToolTaskContext is required",
                start_mono=start_mono,
            )
        if context.task_id != request.task_id:
            return self._immediate_error(
                call_id=request.call_id,
                status=ToolStatus.DENIED,
                code="TASK_CONTEXT_MISMATCH",
                message="ToolRequest.task_id does not match authoritative ToolTaskContext.task_id",
                start_mono=start_mono,
            )
        if context.agent_run_id is not None and context.agent_run_id != request.agent_run_id:
            return self._immediate_error(
                call_id=request.call_id,
                status=ToolStatus.DENIED,
                code="AGENT_RUN_MISMATCH",
                message="ToolRequest.agent_run_id does not match ToolTaskContext.agent_run_id",
                start_mono=start_mono,
            )

        # Validate workspace identifier strictly before touching any persistence or tools.
        fs = self._resolve_filesystem()
        if fs is not None:
            try:
                fs._validate_workspace_id(context.workspace_id)
            except FilesystemError as exc:
                return self._immediate_error(
                    call_id=request.call_id,
                    status=ToolStatus.DENIED,
                    code=exc.code,
                    message=exc.message,
                    details=exc.details,
                    start_mono=start_mono,
                )

        # Validate agent role before proceeding.
        try:
            resolved_agent = _coerce_agent_name(agent_name)
        except ValueError:
            return self._immediate_error(
                call_id=request.call_id,
                status=ToolStatus.DENIED,
                code="UNKNOWN_AGENT",
                message=f"Unknown agent role '{agent_name}'",
                start_mono=start_mono,
            )

        # Step 1: Record tool start & emit tool.started
        preview = _sanitize_arguments_preview(request.arguments)
        await self._record_started(request=request, raw_tool_name=raw_tool_name)
        await self._emit(
            task_id=request.task_id,
            event_type=EventType.TOOL_STARTED,
            data={
                "call_id": str(request.call_id),
                "agent_run_id": str(request.agent_run_id),
                "tool_name": raw_tool_name,
                "reason": request.reason,
                "arguments_preview": preview,
            },
        )

        # Check cancellation before running anything.
        if await self._is_task_cancelled(request.task_id):
            return await self._finalize_failure(
                request=request,
                raw_tool_name=raw_tool_name,
                status=ToolStatus.DENIED,
                error=ErrorDetail(
                    code="TASK_CANCELLED",
                    message="Task cancellation requested; tool invocation aborted",
                ),
                start_mono=start_mono,
            )

        # Step 2: Validate tool_name exists
        try:
            tool_name = _coerce_tool_name(request.tool_name)
        except ValueError:
            return await self._finalize_failure(
                request=request,
                raw_tool_name=raw_tool_name,
                status=ToolStatus.DENIED,
                error=ErrorDetail(
                    code="UNKNOWN_TOOL",
                    message=f"Tool '{raw_tool_name}' is not registered",
                    details={"tool_name": raw_tool_name},
                ),
                start_mono=start_mono,
            )

        # Step 3: Enforce server-side agent permission matrix
        if tool_name not in PERMISSION_MATRIX[resolved_agent]:
            return await self._finalize_failure(
                request=request,
                raw_tool_name=tool_name.value,
                status=ToolStatus.DENIED,
                error=ErrorDetail(
                    code="PERMISSION_DENIED",
                    message=f"Agent '{resolved_agent.value}' is not permitted to invoke '{tool_name.value}'",
                    details={"agent_name": resolved_agent.value, "tool_name": tool_name.value},
                ),
                start_mono=start_mono,
            )

        # Step 4: Validate arguments strictly against tool Pydantic schema
        try:
            validated_args = self.validate_tool_arguments(tool_name, request.arguments)
        except ValidationError as exc:
            details = [
                {
                    "field": ".".join(str(p) for p in err.get("loc", ())),
                    "message": err.get("msg", "Invalid argument"),
                }
                for err in exc.errors()
            ]
            return await self._finalize_failure(
                request=request,
                raw_tool_name=tool_name.value,
                status=ToolStatus.FAILED,
                error=ErrorDetail(
                    code="INVALID_ARGUMENTS",
                    message=f"Invalid arguments for tool '{tool_name.value}'",
                    details=details,
                ),
                start_mono=start_mono,
            )

        # Step 5-7: Dispatch to the appropriate Phase 1-4 manager with security & approvals
        lease_id: str | None = None
        expected_epoch: int | None = None
        try:
            if await self._is_task_cancelled(request.task_id):
                return await self._finalize_failure(
                    request=request,
                    raw_tool_name=tool_name.value,
                    status=ToolStatus.DENIED,
                    error=ErrorDetail(
                        code="TASK_CANCELLED",
                        message="Task cancellation requested; tool invocation aborted",
                    ),
                    start_mono=start_mono,
                )
            if self.workspace_guard is not None:
                lease_id, expected_epoch = await self.workspace_guard.enter_execution(
                    workspace_id=context.workspace_id,
                    task_id=request.task_id,
                )
            result_payload, tool_status, tool_error = await self._dispatch_tool(
                request=request,
                context=context,
                tool_name=tool_name,
                args=validated_args,
                expected_epoch=expected_epoch,
            )
        except TimeoutError:
            return await self._finalize_failure(
                request=request,
                raw_tool_name=tool_name.value,
                status=ToolStatus.FAILED,
                error=ErrorDetail(
                    code="TOOL_TIMEOUT",
                    message=f"Tool '{tool_name.value}' exceeded execution timeout",
                    details={"tool_name": tool_name.value},
                ),
                start_mono=start_mono,
            )
        except asyncio.CancelledError:
            await self._finalize_failure(
                request=request,
                raw_tool_name=tool_name.value,
                status=ToolStatus.FAILED,
                error=ErrorDetail(
                    code="TASK_CANCELLED",
                    message="Tool invocation cancelled",
                ),
                start_mono=start_mono,
            )
            raise
        except Exception as exc:  # noqa: BLE001
            mapped = self._map_domain_exception(exc)
            return await self._finalize_failure(
                request=request,
                raw_tool_name=tool_name.value,
                status=mapped[0],
                error=mapped[1],
                start_mono=start_mono,
            )
        finally:
            if lease_id is not None and self.workspace_guard is not None:
                await self.workspace_guard.exit_execution(
                    workspace_id=context.workspace_id,
                    lease_id=lease_id,
                )

        if tool_status != ToolStatus.SUCCESS:
            assert tool_error is not None
            return await self._finalize_failure(
                request=request,
                raw_tool_name=tool_name.value,
                status=tool_status,
                error=tool_error,
                result=result_payload,
                start_mono=start_mono,
            )

        return await self._finalize_success(
            request=request,
            raw_tool_name=tool_name.value,
            result=result_payload,
            start_mono=start_mono,
        )

    # ------------------------------------------------------------------
    # Tool dispatchers
    # ------------------------------------------------------------------

    async def _dispatch_tool(
        self,
        *,
        request: ToolRequest,
        context: ToolTaskContext,
        tool_name: ToolName,
        args: BaseModel,
        expected_epoch: int | None = None,
    ) -> tuple[dict[str, Any], ToolStatus, ErrorDetail | None]:
        if tool_name == ToolName.CREATE_FILE:
            assert isinstance(args, CreateFileArgs)
            fs = self._require_filesystem()
            res = await self._run_guarded_fs_mutation(
                fs=fs,
                context=context,
                task_id=request.task_id,
                expected_epoch=expected_epoch,
                fn=lambda: fs.create_file(
                    context.workspace_id,
                    args.path,
                    args.content,
                    args.overwrite,
                ),
            )
            return res, ToolStatus.SUCCESS, None

        if tool_name == ToolName.READ_FILE:
            assert isinstance(args, ReadFileArgs)
            fs = self._require_filesystem()
            res = await asyncio.to_thread(
                fs.read_file,
                context.workspace_id,
                args.path,
                args.start_line,
                args.end_line,
                include_internal=False,
            )
            res["content"] = _redact_secrets(res["content"])
            return res, ToolStatus.SUCCESS, None

        if tool_name == ToolName.UPDATE_FILE:
            assert isinstance(args, UpdateFileArgs)
            fs = self._require_filesystem()
            res = await self._run_guarded_fs_mutation(
                fs=fs,
                context=context,
                task_id=request.task_id,
                expected_epoch=expected_epoch,
                fn=lambda: fs.update_file(
                    context.workspace_id,
                    args.path,
                    args.content,
                ),
            )
            return res, ToolStatus.SUCCESS, None

        if tool_name == ToolName.LIST_FILES:
            assert isinstance(args, ListFilesArgs)
            fs = self._require_filesystem()
            res = await asyncio.to_thread(
                fs.list_files,
                context.workspace_id,
                args.path,
                args.recursive,
                include_internal=False,
            )
            return res, ToolStatus.SUCCESS, None

        if tool_name == ToolName.DELETE_FILE:
            assert isinstance(args, DeleteFileArgs)
            return await self._handle_delete_file(
                request=request,
                context=context,
                args=args,
                expected_epoch=expected_epoch,
            )

        if tool_name == ToolName.EXECUTE_COMMAND:
            assert isinstance(args, ExecuteCommandArgs)
            return await self._handle_execute_command(request=request, context=context, args=args)

        if tool_name == ToolName.RUN_TESTS:
            assert isinstance(args, RunTestsArgs)
            return await self._handle_run_tests(request=request, context=context, args=args)

        if tool_name == ToolName.GET_EXECUTION_LOGS:
            assert isinstance(args, GetExecutionLogsArgs)
            return await self._handle_get_execution_logs(context=context, args=args)

        raise ToolRegistryError(f"Unhandled tool '{tool_name.value}'")

    async def _handle_delete_file(
        self,
        *,
        request: ToolRequest,
        context: ToolTaskContext,
        args: DeleteFileArgs,
        expected_epoch: int | None = None,
    ) -> tuple[dict[str, Any], ToolStatus, ErrorDetail | None]:
        fs = self._require_filesystem()

        # Pre-validate path containment & existence before triggering human approval.
        def _preflight() -> str:
            ws_root = fs.get_workspace_path(context.workspace_id)
            target, rel_posix = fs._resolve_workspace_path(
                ws_root,
                args.path,
                allow_root=False,
                allow_internal=False,
            )
            fs._check_ancestors_for_symlink_escape(ws_root, target, rel_posix)
            if target.is_symlink():
                fs._ensure_symlink_safe(ws_root, target, rel_posix)
            if not target.exists() and not target.is_symlink():
                raise WorkspaceFileNotFoundError(
                    f"File '{rel_posix}' does not exist",
                    details={"path": rel_posix},
                )
            return rel_posix

        rel_posix = await asyncio.to_thread(_preflight)

        # Fail closed when approval service is missing.
        if self.approval_service is None:
            return (
                {},
                ToolStatus.DENIED,
                ErrorDetail(
                    code="APPROVAL_SERVICE_UNAVAILABLE",
                    message="Approval service is required for destructive delete_file operations",
                    details={"path": rel_posix},
                ),
            )

        if self.tool_call_persistence is not None:
            await self.tool_call_persistence.record_awaiting_approval(call_id=request.call_id)

        decision = await self.approval_service.request_approval(
            task_id=request.task_id,
            agent_run_id=request.agent_run_id,
            tool_call_id=request.call_id,
            action_type="destructive_file_op",
            summary=f"Delete workspace file '{rel_posix}'",
            arguments={"path": rel_posix},
        )
        if decision.status != ApprovalStatus.APPROVED:
            return (
                {},
                ToolStatus.DENIED,
                ErrorDetail(
                    code="APPROVAL_DENIED",
                    message=f"Deletion of '{rel_posix}' was not approved (status: {decision.status.value})",
                    details={
                        "approval_id": str(decision.approval_id),
                        "status": decision.status.value,
                        "comment": decision.comment,
                    },
                ),
            )

        # Re-check cancellation & workspace state after human approval resolves.
        if await self._is_task_cancelled(request.task_id):
            return (
                {},
                ToolStatus.DENIED,
                ErrorDetail(
                    code="TASK_CANCELLED",
                    message="Task was cancelled or timed out while awaiting deletion approval",
                    details={"path": rel_posix},
                ),
            )

        res = await self._run_guarded_fs_mutation(
            fs=fs,
            context=context,
            task_id=request.task_id,
            expected_epoch=expected_epoch,
            fn=lambda: fs.delete_file(context.workspace_id, rel_posix),
        )
        return res, ToolStatus.SUCCESS, None

    async def _run_guarded_fs_mutation(
        self,
        *,
        fs: FilesystemManager,
        context: ToolTaskContext,
        task_id: UUID,
        expected_epoch: int | None,
        fn: Any,
    ) -> dict[str, Any]:
        def _locked() -> dict[str, Any]:
            with fs.workspace_lock(context.workspace_id):
                if self.workspace_guard is not None:
                    self.workspace_guard.assert_writable_sync(
                        workspace_id=context.workspace_id,
                        task_id=task_id,
                        expected_epoch=expected_epoch,
                    )
                return fn()

        return await asyncio.to_thread(_locked)

    async def _handle_execute_command(
        self,
        *,
        request: ToolRequest,
        context: ToolTaskContext,
        args: ExecuteCommandArgs,
    ) -> tuple[dict[str, Any], ToolStatus, ErrorDetail | None]:
        if self.terminal_manager is None:
            return (
                {},
                ToolStatus.FAILED,
                ErrorDetail(
                    code="TERMINAL_UNAVAILABLE",
                    message="TerminalManager is not configured",
                ),
            )

        effective_timeout = min(args.timeout_seconds, context.default_timeout_seconds)
        exec_req = ExecutionRequest(
            workspace_id=context.workspace_id,
            command=args.command,
            args=list(args.args),
            working_dir=args.working_dir,
            timeout_seconds=effective_timeout,
        )

        async def _on_output(stream: str, chunk: str) -> None:
            event_type = (
                EventType.EXECUTION_STDOUT if stream == "stdout" else EventType.EXECUTION_STDERR
            )
            await self._emit(
                task_id=request.task_id,
                event_type=event_type,
                data={
                    "execution_id": str(exec_req.execution_id),
                    "call_id": str(request.call_id),
                    "chunk": _redact_secrets(self._bound_text(chunk)),
                },
            )

        exec_res = await asyncio.wait_for(
            self.terminal_manager.aexecute(exec_req, on_output=_on_output),
            timeout=effective_timeout + 5,
        )

        stdout = _redact_secrets(self._bound_text(exec_res.stdout))
        stderr = _redact_secrets(self._bound_text(exec_res.stderr))
        payload = {
            "execution_id": str(exec_res.execution_id),
            "exit_code": exec_res.exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "duration_ms": exec_res.duration_ms,
            "timed_out": exec_res.timed_out,
        }

        if exec_res.timed_out or exec_res.status == "TIMEOUT":
            return (
                payload,
                ToolStatus.FAILED,
                ErrorDetail(
                    code="EXECUTION_TIMEOUT",
                    message=f"Command '{exec_res.command}' timed out after {effective_timeout}s",
                    details={"execution_id": str(exec_res.execution_id)},
                ),
            )

        if exec_res.exit_code != 0 or exec_res.status != "SUCCESS":
            return (
                payload,
                ToolStatus.FAILED,
                ErrorDetail(
                    code="COMMAND_FAILED",
                    message=f"Command '{exec_res.command}' exited with code {exec_res.exit_code}",
                    details={"execution_id": str(exec_res.execution_id), "exit_code": exec_res.exit_code},
                ),
            )

        return payload, ToolStatus.SUCCESS, None

    async def _handle_run_tests(
        self,
        *,
        request: ToolRequest,
        context: ToolTaskContext,
        args: RunTestsArgs,
    ) -> tuple[dict[str, Any], ToolStatus, ErrorDetail | None]:
        if self.testing_manager is None:
            return (
                {},
                ToolStatus.FAILED,
                ErrorDetail(
                    code="TESTING_UNAVAILABLE",
                    message="TestingManager is not configured",
                ),
            )

        effective_timeout = min(args.timeout_seconds, context.default_timeout_seconds)
        execution_id = uuid4()

        await self._emit(
            task_id=request.task_id,
            event_type=EventType.TEST_STARTED,
            data={
                "execution_id": str(execution_id),
                "framework": args.framework,
                "command": args.target or args.framework,
            },
        )

        async def _on_output(stream: str, chunk: str) -> None:
            event_type = (
                EventType.EXECUTION_STDOUT if stream == "stdout" else EventType.EXECUTION_STDERR
            )
            await self._emit(
                task_id=request.task_id,
                event_type=event_type,
                data={
                    "execution_id": str(execution_id),
                    "call_id": str(request.call_id),
                    "chunk": _redact_secrets(self._bound_text(chunk)),
                },
            )

        fw_arg: TestFramework | str | None = None if args.framework == "auto" else args.framework
        report = await asyncio.wait_for(
            self.testing_manager.arun_tests(
                context.workspace_id,
                framework=fw_arg,
                target=args.target,
                timeout_seconds=effective_timeout,
                on_output=_on_output,
            ),
            timeout=effective_timeout + 10,
        )

        payload = self._format_test_report_payload(execution_id=execution_id, report=report)

        await self._emit(
            task_id=request.task_id,
            event_type=EventType.TEST_COMPLETED,
            data={
                "execution_id": str(execution_id),
                "framework": payload["framework"],
                "status": payload["status"],
                "counts_known": payload["counts_known"],
                "passed": payload["passed"],
                "failed": payload["failed"],
                "skipped": payload["skipped"],
                "duration_ms": payload["duration_ms"],
            },
        )

        if report.infrastructure_error:
            err_msg = report.ai_feedback.summary or "Test execution infrastructure failure"
            return (
                payload,
                ToolStatus.FAILED,
                ErrorDetail(
                    code="TEST_INFRASTRUCTURE_ERROR",
                    message=_redact_secrets(err_msg),
                    details={"framework": payload["framework"]},
                ),
            )

        if report.timed_out or report.status == TestStatus.TIMEOUT:
            return (
                payload,
                ToolStatus.FAILED,
                ErrorDetail(
                    code="TEST_TIMEOUT",
                    message=f"Test run timed out after {effective_timeout}s",
                    details={"framework": payload["framework"]},
                ),
            )

        if report.status == TestStatus.ERROR:
            return (
                payload,
                ToolStatus.FAILED,
                ErrorDetail(
                    code="TEST_ERROR",
                    message=_redact_secrets(report.ai_feedback.summary),
                    details={"framework": payload["framework"]},
                ),
            )

        return payload, ToolStatus.SUCCESS, None

    async def _handle_get_execution_logs(
        self,
        *,
        context: ToolTaskContext,
        args: GetExecutionLogsArgs,
    ) -> tuple[dict[str, Any], ToolStatus, ErrorDetail | None]:
        if self.execution_log_provider is None:
            return (
                {},
                ToolStatus.FAILED,
                ErrorDetail(
                    code="EXECUTION_LOG_SERVICE_UNAVAILABLE",
                    message="Execution log provider is not configured",
                ),
            )

        raw_logs = await self.execution_log_provider.get_logs(
            task_id=context.task_id,
            workspace_id=context.workspace_id,
            execution_id=args.execution_id,
            limit=args.limit,
        )

        sanitized_logs: list[dict[str, Any]] = []
        for entry in raw_logs[: args.limit]:
            # Enforce strict task/workspace isolation if provider attaches identifiers.
            entry_task = entry.get("task_id")
            entry_ws = entry.get("workspace_id")
            if entry_task is not None and str(entry_task) != str(context.task_id):
                continue
            if entry_ws is not None and str(entry_ws) != context.workspace_id:
                continue

            sanitized_logs.append(
                {
                    "execution_id": str(entry.get("execution_id", "")),
                    "command": _redact_secrets(str(entry.get("command", ""))),
                    "exit_code": entry.get("exit_code"),
                    "stdout": _redact_secrets(self._bound_text(str(entry.get("stdout", "")))),
                    "stderr": _redact_secrets(self._bound_text(str(entry.get("stderr", "")))),
                    "status": str(entry.get("status", "UNKNOWN")),
                    "started_at": (
                        entry["started_at"].isoformat()
                        if isinstance(entry.get("started_at"), datetime)
                        else str(entry.get("started_at", ""))
                    ),
                }
            )

        return {"logs": sanitized_logs}, ToolStatus.SUCCESS, None

    # ------------------------------------------------------------------
    # Helpers: formatting, audit persistence, eventing, error mapping
    # ------------------------------------------------------------------

    def _format_test_report_payload(
        self,
        *,
        execution_id: UUID,
        report: TestReport,
    ) -> dict[str, Any]:
        # Preserve unknown counts (None) when output could not be parsed reliably.
        stdout_parts = [r.stdout for r in report.results if r.stdout]
        stderr_parts = [r.stderr for r in report.results if r.stderr]
        if report.results:
            actual_exec_id = str(report.results[0].execution_id)
        else:
            actual_exec_id = str(execution_id)

        if report.status in {TestStatus.PASSED, TestStatus.SKIPPED}:
            contract_status = "PASSED"
        elif report.status == TestStatus.FAILED:
            contract_status = "FAILED"
        else:
            contract_status = "ERROR"

        feedback = report.ai_feedback.model_dump(mode="json")
        feedback["relevant_output"] = _redact_secrets(str(feedback.get("relevant_output", "")))

        return {
            "execution_id": actual_exec_id,
            "framework": report.framework.value,
            "status": contract_status,
            "counts_known": report.counts_known,
            "passed": report.passed,
            "failed": report.failed,
            "skipped": report.skipped,
            "total": report.total,
            "timed_out": report.timed_out,
            "infrastructure_error": report.infrastructure_error,
            "stdout": _redact_secrets(self._bound_text("\n".join(stdout_parts))),
            "stderr": _redact_secrets(self._bound_text("\n".join(stderr_parts))),
            "failures": [f.model_dump(mode="json") for f in report.ai_feedback.failures],
            "ai_feedback": feedback,
            "duration_ms": report.total_duration_ms,
        }

    def _resolve_filesystem(self) -> FilesystemManager | None:
        if self.filesystem_manager is not None:
            return self.filesystem_manager
        if self.terminal_manager is not None:
            return self.terminal_manager.filesystem
        if self.testing_manager is not None:
            return self.testing_manager.filesystem
        return None

    def _require_filesystem(self) -> FilesystemManager:
        fs = self._resolve_filesystem()
        if fs is None:
            raise ToolRegistryError(
                "FilesystemManager is not configured",
                code="FILESYSTEM_UNAVAILABLE",
            )
        return fs

    def _bound_text(self, text: str) -> str:
        if len(text) <= self.max_output_chars:
            return text
        return f"{text[: self.max_output_chars]}\n...[truncated at {self.max_output_chars} chars]"

    def _map_domain_exception(self, exc: Exception) -> tuple[ToolStatus, ErrorDetail]:
        if isinstance(exc, ToolRegistryError):
            return (
                ToolStatus.FAILED,
                ErrorDetail(code=exc.code, message=_redact_secrets(exc.message)),
            )
        if isinstance(
            exc,
            (FilesystemError, TerminalError, TestingError, DockerManagerError, WorkspaceLifecycleError),
        ):
            denied_codes = {
                "PATH_TRAVERSAL_DENIED",
                "SYMLINK_ESCAPE_DENIED",
                "PATH_SECURITY_ERROR",
                "PERMISSION_DENIED",
                "COMMAND_NOT_ALLOWED",
                "INVALID_WORKING_DIRECTORY",
                "INVALID_WORKSPACE",
                "INVALID_PROJECT_ID",
                "FORBIDDEN",
                "WORKSPACE_DELETED",
                "WORKSPACE_DELETING",
                "TASK_CANCELLED",
                "ARTIFACT_ACCESS_DENIED",
            }
            status = ToolStatus.DENIED if exc.code in denied_codes else ToolStatus.FAILED
            return (
                status,
                ErrorDetail(
                    code=exc.code,
                    message=_redact_secrets(exc.message),
                    details=getattr(exc, "details", None),
                ),
            )
        return (
            ToolStatus.FAILED,
            ErrorDetail(
                code="TOOL_EXECUTION_ERROR",
                message=_redact_secrets(f"Unexpected tool failure: {exc}"),
            ),
        )

    async def _is_task_cancelled(self, task_id: UUID) -> bool:
        if self.cancellation_checker is None:
            return False
        return bool(await self.cancellation_checker.is_cancelled(task_id))

    async def _record_started(self, *, request: ToolRequest, raw_tool_name: str) -> None:
        if self.tool_call_persistence is None:
            return
        await self.tool_call_persistence.record_started(
            call_id=request.call_id,
            task_id=request.task_id,
            agent_run_id=request.agent_run_id,
            tool_name=raw_tool_name,
            arguments=_sanitize_arguments_preview(request.arguments),
            reason=request.reason,
        )

    async def _emit(
        self,
        *,
        task_id: UUID,
        event_type: EventType,
        data: dict[str, Any],
    ) -> None:
        if self.event_publisher is None:
            return
        await self.event_publisher.publish(
            task_id=task_id,
            event_type=event_type,
            data=data,
        )

    def _immediate_error(
        self,
        *,
        call_id: UUID,
        status: ToolStatus,
        code: str,
        message: str,
        start_mono: float,
        details: Any | None = None,
    ) -> ToolResponse:
        duration_ms = max(0, int((time.monotonic() - start_mono) * 1000))
        return ToolResponse(
            call_id=call_id,
            status=status,
            result={},
            error=ErrorDetail(code=code, message=_redact_secrets(message), details=details),
            duration_ms=duration_ms,
        )

    async def _finalize_success(
        self,
        *,
        request: ToolRequest,
        raw_tool_name: str,
        result: dict[str, Any],
        start_mono: float,
    ) -> ToolResponse:
        duration_ms = max(0, int((time.monotonic() - start_mono) * 1000))
        if self.tool_call_persistence is not None:
            await self.tool_call_persistence.record_completed(
                call_id=request.call_id,
                status=ToolStatus.SUCCESS,
                result=result,
                error=None,
                duration_ms=duration_ms,
            )
        await self._emit(
            task_id=request.task_id,
            event_type=EventType.TOOL_COMPLETED,
            data={
                "call_id": str(request.call_id),
                "agent_run_id": str(request.agent_run_id),
                "tool_name": raw_tool_name,
                "duration_ms": duration_ms,
                "result_summary": _sanitize_result_summary(result),
            },
        )
        return ToolResponse(
            call_id=request.call_id,
            status=ToolStatus.SUCCESS,
            result=result,
            error=None,
            duration_ms=duration_ms,
        )

    async def _finalize_failure(
        self,
        *,
        request: ToolRequest,
        raw_tool_name: str,
        status: ToolStatus,
        error: ErrorDetail,
        start_mono: float,
        result: dict[str, Any] | None = None,
    ) -> ToolResponse:
        duration_ms = max(0, int((time.monotonic() - start_mono) * 1000))
        error_dict = error.model_dump(mode="json")
        if self.tool_call_persistence is not None:
            await self.tool_call_persistence.record_completed(
                call_id=request.call_id,
                status=status,
                result=result,
                error=error_dict,
                duration_ms=duration_ms,
            )
        await self._emit(
            task_id=request.task_id,
            event_type=EventType.TOOL_FAILED,
            data={
                "call_id": str(request.call_id),
                "agent_run_id": str(request.agent_run_id),
                "tool_name": raw_tool_name,
                "status": status.value,
                "error_code": error.code,
                "message": error.message,
                "duration_ms": duration_ms,
            },
        )
        return ToolResponse(
            call_id=request.call_id,
            status=status,
            result=result or {},
            error=error,
            duration_ms=duration_ms,
        )


# ---------------------------------------------------------------------------
# Internal sanitization & coercion helpers
# ---------------------------------------------------------------------------


def _coerce_agent_name(agent_name: AgentName | str) -> AgentName:
    if isinstance(agent_name, AgentName):
        return agent_name
    return AgentName(str(agent_name).strip().lower())


def _coerce_tool_name(tool_name: ToolName | str) -> ToolName:
    if isinstance(tool_name, ToolName):
        return tool_name
    return ToolName(str(tool_name).strip().lower())


def _redact_secrets(text: str) -> str:
    return redact_string(text)


def _sanitize_arguments_preview(arguments: dict[str, Any]) -> dict[str, Any]:
    redacted_mapping = redact_secrets(arguments)
    if not isinstance(redacted_mapping, dict):
        return {}
    preview: dict[str, Any] = {}
    for key, val in redacted_mapping.items():
        if isinstance(val, str):
            safe_val = redact_string(val)
            if len(safe_val) > DEFAULT_PREVIEW_VALUE_CHARS:
                orig_len = len(str(arguments.get(key, val)))
                safe_val = f"{safe_val[:DEFAULT_PREVIEW_VALUE_CHARS]}...({orig_len} chars)"
            preview[str(key)] = safe_val
        elif isinstance(val, list):
            preview[str(key)] = [
                redact_string(str(item))[:DEFAULT_PREVIEW_VALUE_CHARS] for item in val[:20]
            ]
        else:
            preview[str(key)] = val
    return preview


def _sanitize_result_summary(result: dict[str, Any]) -> dict[str, Any]:
    sanitized_result = redact_secrets(result)
    if not isinstance(sanitized_result, dict):
        return {}
    summary: dict[str, Any] = {}
    for key, val in sanitized_result.items():
        if key in {"content", "stdout", "stderr"} and isinstance(val, str):
            summary[f"{key}_length"] = len(val)
        elif key == "entries" and isinstance(val, list):
            summary["entry_count"] = len(val)
        elif key == "logs" and isinstance(val, list):
            summary["log_count"] = len(val)
        else:
            summary[key] = redact_secrets(val)
    return summary
