"""Phase 6C: Trusted bridge connecting Kartik's AI agents to Amrit's execution engine.

Connects validated agent outputs (``DeveloperOutput``, ``TestingOutput``,
``DebuggingOutput``) and ``AgentContext`` to the canonical ``ToolRegistry`` and
``WorkspaceLifecycleManager`` without duplicating orchestrator control flow,
workers, or execution managers.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

from backend.agents.context import AgentContext
from backend.agents.schemas import (
    DebuggingOutput,
    DeveloperOutput,
    TestCase,
    TestingOutput,
    TestResult as AgentStaticTestResult,
)
from backend.schemas.common import AgentName, TaskStatus, ToolName, ToolStatus
from backend.tools.export_manager import ExportConfig
from backend.tools.git_manager import GitCheckpointResult, GitManager
from backend.tools.redaction import redact_secrets, redact_string
from backend.tools.registry import (
    ToolRegistry,
    ToolRequest,
    ToolResponse,
    ToolTaskContext,
)
from backend.tools.terminal import ExecutionResult
from backend.tools.workspace_lifecycle import (
    AuthorizedExportResult,
    WorkspaceAccessBinding,
    WorkspaceActor,
    WorkspaceAuthorizationError,
    WorkspaceLifecycleError,
    WorkspaceLifecycleManager,
)


class DebugRetryExhaustedError(WorkspaceLifecycleError):
    """Raised when bounded debug cycles exceed configured maximum retries."""

    def __init__(self, debug_cycle: int, max_debug_cycles: int) -> None:
        super().__init__(
            f"Debugging retry budget exhausted (cycle {debug_cycle} > max {max_debug_cycles})",
            code="DEBUG_RETRY_EXHAUSTED",
            details={"debug_cycle": debug_cycle, "max_debug_cycles": max_debug_cycles},
        )


class HumanInterventionRequiredError(WorkspaceLifecycleError):
    """Raised when DebuggerAgent reports issues requiring human intervention."""

    def __init__(self, reasons: list[str]) -> None:
        super().__init__(
            "Human intervention required before applying automated fixes",
            code="HUMAN_INTERVENTION_REQUIRED",
            details={"reasons": list(reasons)},
        )


class TrustedExecutionSession(BaseModel):
    """Authoritative server-side identity & workspace binding for an agent run.

    Must ONLY be constructed by the trusted backend worker / orchestrator from
    database records and verified auth context — never from LLM JSON outputs.
    """

    model_config = ConfigDict(extra="forbid")

    user_id: UUID | str
    project_id: UUID
    workspace_id: str = Field(min_length=1, max_length=128)
    task_id: UUID
    agent_run_id: UUID
    agent_name: AgentName
    authorized: bool = False
    is_system: bool = False
    default_timeout_seconds: int = Field(default=120, ge=1, le=300)
    constraints: dict[str, Any] = Field(default_factory=dict)

    def require_authorized(self) -> None:
        if not self.authorized:
            raise WorkspaceAuthorizationError(
                f"Execution session for task '{self.task_id}' is not authorized"
            )

    def to_workspace_actor(self) -> WorkspaceActor:
        self.require_authorized()
        return WorkspaceActor(user_id=self.user_id, is_system=self.is_system)

    def to_workspace_access(self) -> WorkspaceAccessBinding:
        self.require_authorized()
        return WorkspaceAccessBinding(
            project_id=self.project_id,
            owner_user_id=self.user_id,
            workspace_id=self.workspace_id,
            task_id=self.task_id,
        )

    def to_tool_task_context(self) -> ToolTaskContext:
        self.require_authorized()
        return ToolTaskContext(
            task_id=self.task_id,
            project_id=self.project_id,
            workspace_id=self.workspace_id,
            agent_run_id=self.agent_run_id,
            default_timeout_seconds=self.default_timeout_seconds,
        )

    def build_agent_context(
        self,
        *,
        user_requirement: str,
        current_state: TaskStatus,
        architecture: dict[str, Any] | None = None,
        implementation_plan: dict[str, Any] | None = None,
        previous_agent_outputs: dict[str, Any] | None = None,
        execution_history: list[dict[str, Any]] | None = None,
    ) -> AgentContext:
        """Build Kartik's ``AgentContext`` populated with server-enforced tools."""
        self.require_authorized()
        return AgentContext(
            task_id=self.task_id,
            project_id=self.project_id,
            workspace_id=self.workspace_id,
            agent_run_id=self.agent_run_id,
            user_requirement=user_requirement,
            current_state=current_state,
            architecture=architecture,
            implementation_plan=implementation_plan,
            previous_agent_outputs=dict(previous_agent_outputs or {}),
            execution_history=list(execution_history or []),
            available_tools=ToolRegistry.list_tools_for_agent(self.agent_name),
            constraints=dict(self.constraints),
        )


class RuntimeTestFeedback(BaseModel):
    """Structured test/execution feedback derived from real containerized test runs."""

    execution_id: str | None = None
    framework: str = "unknown"
    status: Literal["PASSED", "FAILED", "ERROR"]
    counts_known: bool = False
    passed: int | None = None
    failed: int | None = None
    skipped: int | None = None
    total: int | None = None
    timed_out: bool = False
    infrastructure_error: bool = False
    retry_eligible: bool = False
    summary: str = ""
    failures: list[dict[str, Any]] = Field(default_factory=list)
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    error_code: str | None = None
    error_message: str | None = None


class CompositeCancellationChecker:
    """Checks both in-process WorkspaceLifecycleManager and DB cancellation state."""

    def __init__(
        self,
        lifecycle_manager: WorkspaceLifecycleManager,
        *,
        db_is_cancelled: Callable[[UUID], Awaitable[bool]] | None = None,
    ) -> None:
        self._lifecycle = lifecycle_manager
        self._db_is_cancelled = db_is_cancelled

    async def is_cancelled(self, task_id: UUID) -> bool:
        if await self._lifecycle.is_cancelled(task_id):
            return True
        if self._db_is_cancelled is not None:
            return bool(await self._db_is_cancelled(task_id))
        return False


class AgentToolBridge:
    """Connects Kartik's validated AI agent schemas to Amrit's execution engine."""

    def __init__(
        self,
        *,
        tool_registry: ToolRegistry,
        lifecycle_manager: WorkspaceLifecycleManager,
        git_manager: GitManager | None = None,
    ) -> None:
        self.tool_registry = tool_registry
        self.lifecycle_manager = lifecycle_manager
        self.git_manager = git_manager or lifecycle_manager.git_manager

    # ------------------------------------------------------------------
    # DeveloperOutput -> ToolRegistry (create_file / update_file / delete_file)
    # ------------------------------------------------------------------

    async def apply_developer_output(
        self,
        session: TrustedExecutionSession,
        output: DeveloperOutput,
        *,
        reason_prefix: str = "Apply DeveloperAgent artifact",
    ) -> list[ToolResponse]:
        """Persist validated ``DeveloperOutput`` artifacts strictly through ToolRegistry."""
        session.require_authorized()
        if session.agent_name not in {AgentName.DEVELOPER, AgentName.DEBUGGER}:
            raise WorkspaceAuthorizationError(
                f"Agent '{session.agent_name.value}' is not authorized to apply implementation files"
            )

        ctx = session.to_tool_task_context()
        existing_paths = await self._list_existing_files(session=session, ctx=ctx)
        responses: list[ToolResponse] = []

        for gf in output.generated_files:
            if gf.path in existing_paths:
                req = ToolRequest(
                    task_id=session.task_id,
                    agent_run_id=session.agent_run_id,
                    tool_name=ToolName.UPDATE_FILE,
                    arguments={"path": gf.path, "content": gf.content},
                    reason=f"{reason_prefix}: update {gf.path}"[:500],
                )
            else:
                req = ToolRequest(
                    task_id=session.task_id,
                    agent_run_id=session.agent_run_id,
                    tool_name=ToolName.CREATE_FILE,
                    arguments={"path": gf.path, "content": gf.content, "overwrite": False},
                    reason=f"{reason_prefix}: create {gf.path}"[:500],
                )
            resp = await self.tool_registry.invoke(req, session.agent_name, context=ctx)
            responses.append(resp)
            if resp.status == ToolStatus.DENIED:
                return responses
            if resp.status == ToolStatus.SUCCESS:
                existing_paths.add(gf.path)

        for change in output.changes:
            if change.change_type != "delete":
                continue
            del_req = ToolRequest(
                task_id=session.task_id,
                agent_run_id=session.agent_run_id,
                tool_name=ToolName.DELETE_FILE,
                arguments={"path": change.file_path},
                reason=f"{reason_prefix}: delete {change.file_path}"[:500],
            )
            del_resp = await self.tool_registry.invoke(del_req, session.agent_name, context=ctx)
            responses.append(del_resp)
            if del_resp.status == ToolStatus.DENIED:
                return responses

        return responses

    # ------------------------------------------------------------------
    # Container Command & Runtime Test Execution -> Feedback
    # ------------------------------------------------------------------

    async def execute_workspace_command(
        self,
        session: TrustedExecutionSession,
        *,
        command: str,
        args: list[str] | None = None,
        working_dir: str = ".",
        timeout_seconds: int = 120,
        reason: str = "Execute project verification command",
    ) -> ToolResponse:
        """Invoke ``execute_command`` through ToolRegistry under trusted session binding."""
        session.require_authorized()
        ctx = session.to_tool_task_context()
        req = ToolRequest(
            task_id=session.task_id,
            agent_run_id=session.agent_run_id,
            tool_name=ToolName.EXECUTE_COMMAND,
            arguments={
                "command": command,
                "args": list(args or []),
                "working_dir": working_dir,
                "timeout_seconds": min(timeout_seconds, session.default_timeout_seconds),
            },
            reason=reason[:500],
        )
        return await self.tool_registry.invoke(req, session.agent_name, context=ctx)

    async def run_and_evaluate_tests(
        self,
        session: TrustedExecutionSession,
        *,
        framework: Literal["pytest", "npm_test", "auto"] = "auto",
        target: str | None = None,
        timeout_seconds: int = 120,
        reason: str = "Execute project test suite in Docker sandbox",
    ) -> tuple[ToolResponse, RuntimeTestFeedback]:
        """Run containerized tests via ToolRegistry and preserve nullable counts/classification."""
        session.require_authorized()
        ctx = session.to_tool_task_context()
        req = ToolRequest(
            task_id=session.task_id,
            agent_run_id=session.agent_run_id,
            tool_name=ToolName.RUN_TESTS,
            arguments={
                "framework": framework,
                "target": target,
                "timeout_seconds": min(timeout_seconds, session.default_timeout_seconds),
            },
            reason=reason[:500],
        )
        resp = await self.tool_registry.invoke(req, session.agent_name, context=ctx)
        result = resp.result or {}
        infra_err = bool(result.get("infrastructure_error", False))
        timed_out = bool(result.get("timed_out", False))
        raw_status = str(result.get("status", "ERROR"))
        if raw_status not in {"PASSED", "FAILED", "ERROR"}:
            raw_status = "ERROR"

        if resp.status == ToolStatus.DENIED:
            raw_status = "ERROR"
            infra_err = True

        # Retry debugging only on actual application/test failures (never on infra errors or denial).
        retry_eligible = (
            resp.status != ToolStatus.DENIED
            and not infra_err
            and raw_status in {"FAILED", "ERROR"}
        )

        ai_feedback = result.get("ai_feedback") or {}
        summary = redact_string(
            str(
                ai_feedback.get("summary")
                or (resp.error.message if resp.error else "")
                or f"Test status: {raw_status}"
            )
        )
        feedback = RuntimeTestFeedback(
            execution_id=result.get("execution_id"),
            framework=str(result.get("framework", framework)),
            status=raw_status,  # type: ignore[arg-type]
            counts_known=bool(result.get("counts_known", False)),
            passed=result.get("passed"),
            failed=result.get("failed"),
            skipped=result.get("skipped"),
            total=result.get("total"),
            timed_out=timed_out,
            infrastructure_error=infra_err,
            retry_eligible=retry_eligible,
            summary=summary,
            failures=redact_secrets(list(result.get("failures", []))),
            stdout=redact_string(str(result.get("stdout", ""))),
            stderr=redact_string(str(result.get("stderr", ""))),
            duration_ms=int(result.get("duration_ms", resp.duration_ms)),
            error_code=resp.error.code if resp.error else None,
            error_message=redact_string(resp.error.message) if resp.error else None,
        )
        return resp, feedback

    # ------------------------------------------------------------------
    # Execution Feedback & DebuggerAgent Integration
    # ------------------------------------------------------------------

    def attach_execution_feedback_to_context(
        self,
        context: AgentContext,
        *,
        planned_task_id: str,
        runtime_feedback: RuntimeTestFeedback | None = None,
        command_response: ToolResponse | None = None,
        execution_result: ExecutionResult | None = None,
    ) -> AgentContext:
        """Attach sanitized runtime test/command diagnostics to ``AgentContext``."""
        new_history = list(context.execution_history)
        new_prev = dict(context.previous_agent_outputs)

        if command_response is not None:
            new_history.append(
                {
                    "type": "tool_command",
                    "status": command_response.status.value,
                    "result": redact_secrets(command_response.result),
                    "error": (
                        redact_secrets(command_response.error.model_dump(mode="json"))
                        if command_response.error
                        else None
                    ),
                }
            )
        if execution_result is not None:
            new_history.append(
                {
                    "type": "execution_result",
                    "execution_id": str(execution_result.execution_id),
                    "command": redact_string(execution_result.command),
                    "exit_code": execution_result.exit_code,
                    "stdout": redact_string(execution_result.stdout),
                    "stderr": redact_string(execution_result.stderr),
                    "timed_out": execution_result.timed_out,
                    "duration_ms": execution_result.duration_ms,
                    "status": execution_result.status,
                }
            )

        if runtime_feedback is not None:
            new_history.append({"type": "runtime_test_feedback", **runtime_feedback.model_dump(mode="json")})
            tester_key = f"tester_{planned_task_id}"
            if tester_key not in new_prev:
                # Synthesize TestingOutput strictly mirroring runtime facts for DebuggerAgent.
                runtime_results = [
                    AgentStaticTestResult(
                        test_name=str(f.get("test_name") or f"runtime_failure_{idx + 1}")[:200],
                        status="suspected_failure" if runtime_feedback.status != "PASSED" else "verified",
                        severity="high" if runtime_feedback.status != "PASSED" else "info",
                        finding=redact_string(str(f.get("error_message") or runtime_feedback.summary or "Failure")),
                        evidence=redact_string(
                            f"exit/stderr: {runtime_feedback.stderr or runtime_feedback.stdout}"[:1000]
                        ),
                        is_verified=not runtime_feedback.infrastructure_error,
                    )
                    for idx, f in enumerate(runtime_feedback.failures[:20])
                ]
                if not runtime_results:
                    runtime_results.append(
                        AgentStaticTestResult(
                            test_name="container_runtime_suite",
                            status="verified" if runtime_feedback.status == "PASSED" else "suspected_failure",
                            severity="info" if runtime_feedback.status == "PASSED" else "high",
                            finding=runtime_feedback.summary or f"Status: {runtime_feedback.status}",
                            evidence=redact_string((runtime_feedback.stderr or runtime_feedback.stdout)[:1000]),
                            is_verified=not runtime_feedback.infrastructure_error,
                        )
                    )
                overall: Literal["pass", "fail", "needs_review"] = (
                    "pass"
                    if runtime_feedback.status == "PASSED" and runtime_feedback.counts_known
                    else ("needs_review" if not runtime_feedback.counts_known else "fail")
                )
                synthesized = TestingOutput(
                    task_id=planned_task_id,
                    testing_summary=runtime_feedback.summary or "Container test execution feedback",
                    test_cases=[
                        TestCase(
                            test_name=r.test_name,
                            description="Runtime containerized test execution",
                            acceptance_criterion="All runtime checks pass in sandbox",
                            expected_result="0 failed tests",
                            test_steps=[f"Run {runtime_feedback.framework} in sandbox"],
                        )
                        for r in runtime_results
                    ],
                    results=runtime_results,
                    suspected_defects=(
                        [runtime_feedback.summary]
                        if runtime_feedback.status != "PASSED" and not runtime_feedback.infrastructure_error
                        else []
                    ),
                    overall_assessment=overall,
                    testing_notes=(
                        f"counts_known={runtime_feedback.counts_known}, "
                        f"passed={runtime_feedback.passed}, failed={runtime_feedback.failed}, "
                        f"skipped={runtime_feedback.skipped}, infrastructure_error={runtime_feedback.infrastructure_error}"
                    ),
                )
                new_prev[tester_key] = synthesized.model_dump(mode="json")

        return context.model_copy(
            update={
                "execution_history": new_history,
                "previous_agent_outputs": new_prev,
            }
        )

    async def apply_debugger_fixes(
        self,
        session: TrustedExecutionSession,
        output: DebuggingOutput,
        *,
        debug_cycle: int,
        max_debug_cycles: int = 3,
        reason_prefix: str = "Apply DebuggerAgent targeted fix",
    ) -> list[ToolResponse]:
        """Enforce bounded debug cycle limits and apply ``ProposedFix`` via ToolRegistry."""
        session.require_authorized()
        if session.agent_name != AgentName.DEBUGGER:
            raise WorkspaceAuthorizationError(
                f"Expected debugger session, got '{session.agent_name.value}'"
            )
        if debug_cycle > max_debug_cycles:
            raise DebugRetryExhaustedError(debug_cycle, max_debug_cycles)
        if output.human_intervention_required:
            raise HumanInterventionRequiredError(output.human_intervention_required)

        ctx = session.to_tool_task_context()
        responses: list[ToolResponse] = []
        for fix in output.proposed_fixes:
            if fix.change_type == "create":
                tool_name = ToolName.CREATE_FILE
                args = {"path": fix.file_path, "content": fix.proposed_content, "overwrite": False}
            elif fix.change_type == "modify":
                tool_name = ToolName.UPDATE_FILE
                args = {"path": fix.file_path, "content": fix.proposed_content}
            else:
                tool_name = ToolName.DELETE_FILE
                args = {"path": fix.file_path}

            req = ToolRequest(
                task_id=session.task_id,
                agent_run_id=session.agent_run_id,
                tool_name=tool_name,
                arguments=args,
                reason=f"{reason_prefix} (cycle {debug_cycle}): {fix.explanation}"[:500],
            )
            resp = await self.tool_registry.invoke(req, AgentName.DEBUGGER, context=ctx)
            responses.append(resp)
            if resp.status == ToolStatus.DENIED:
                return responses
        return responses

    # ------------------------------------------------------------------
    # Trusted Orchestrator-Only Git Checkpoint & Export Operations
    # ------------------------------------------------------------------

    async def create_checkpoint(
        self,
        session: TrustedExecutionSession,
        *,
        label: str,
        description: str | None = None,
        allow_clean: bool = True,
    ) -> GitCheckpointResult:
        """Create a Git checkpoint under trusted orchestrator control (never agent-callable)."""
        session.require_authorized()
        if self.git_manager is None:
            raise WorkspaceLifecycleError("GitManager is not configured", code="GIT_UNAVAILABLE")
        await self.lifecycle_manager.assert_execution_allowed(
            workspace_id=session.workspace_id, task_id=session.task_id
        )
        return await self.git_manager.acreate_checkpoint(
            session.workspace_id,
            label=label,
            description=description,
            allow_clean=allow_clean,
        )

    async def create_export(
        self,
        session: TrustedExecutionSession,
        *,
        config: ExportConfig | None = None,
        export_id: str | None = None,
    ) -> AuthorizedExportResult:
        """Package and SHA-256 verify a workspace archive under authorization & locking."""
        actor = session.to_workspace_actor()
        access = session.to_workspace_access()
        return await self.lifecycle_manager.export_workspace(
            actor=actor, access=access, config=config, export_id=export_id
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _list_existing_files(
        self,
        *,
        session: TrustedExecutionSession,
        ctx: ToolTaskContext,
    ) -> set[str]:
        list_req = ToolRequest(
            task_id=session.task_id,
            agent_run_id=session.agent_run_id,
            tool_name=ToolName.LIST_FILES,
            arguments={"path": "", "recursive": True},
            reason="Inspect workspace before applying generated artifacts",
        )
        list_resp = await self.tool_registry.invoke(list_req, session.agent_name, context=ctx)
        if list_resp.status != ToolStatus.SUCCESS:
            return set()
        return {
            str(entry["path"])
            for entry in list_resp.result.get("entries", [])
            if entry.get("type") == "file"
        }
