"""Phase 6C: End-to-End Integration Tests (Agents + Worker + ToolRegistry + Execution Engine)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import os
from pathlib import Path
import sys
from typing import Any
from uuid import UUID, uuid4
import zipfile

import docker
from httpx import ASGITransport, AsyncClient
import pytest

from backend.agents.architect import ArchitectAgent
from backend.agents.debugger import DebuggerAgent
from backend.agents.developer import DeveloperAgent
from backend.agents.planner import PlannerAgent
from backend.agents.schemas import (
    ArchitectureOutput,
    ArchitectureOverview,
    ComponentDefinition,
    DebugIssue,
    DebuggingOutput,
    DeveloperOutput,
    DirectoryStructure,
    GeneratedFile,
    ImplementationChange,
    ModuleDefinition,
    PlannedTask,
    PlannerOutput,
    ProposedFix,
    RequirementsSummary,
    TechnologyDecision,
    TestingOutput,
)
from backend.config import Settings
from backend.database.database import configure_database
from backend.llm.schemas import GenerateRequest, GenerateResponse
from backend.main import create_app
from backend.schemas.common import AgentName, ApprovalStatus, EventType, TaskStatus, ToolName, ToolStatus
from backend.services import task_service
from backend.tools import (
    REDACTED_PLACEHOLDER,
    AgentToolBridge,
    ApprovalDecision,
    CompositeCancellationChecker,
    ContainerConfig,
    DebugRetryExhaustedError,
    DockerManager,
    ExecutionRequest,
    ExecutionResult,
    ExportManager,
    FilesystemManager,
    GitManager,
    TerminalManager,
    TestingManager,
    ToolRegistry,
    ToolRequest,
    TrustedExecutionSession,
    WorkspaceAuthorizationError,
    WorkspaceLifecycleManager,
)
from tests.conftest import auth_header, register_and_get_token


# ---------------------------------------------------------------------------
# Deterministic Test Doubles (Mocked LLM Responses & In-Memory Approval/Persistence)
# ---------------------------------------------------------------------------


class MockLLMGateway:
    """Deterministic gateway returning pre-configured Pydantic agent outputs."""

    def __init__(self, scripted_outputs: list[Any]) -> None:
        self._outputs = list(scripted_outputs)
        self.requests: list[GenerateRequest] = []

    async def generate(self, request: GenerateRequest) -> GenerateResponse:
        self.requests.append(request)
        if not self._outputs:
            raise AssertionError("MockLLMGateway ran out of scripted outputs")
        parsed = self._outputs.pop(0)
        return GenerateResponse(
            content=parsed.model_dump_json(),
            parsed=parsed,
            provider="gemini",
            model="gemini/gemini-2.0-flash",
            finish_reason="stop",
            latency_ms=5,
        )


class InMemoryApprovalService:
    def __init__(self, decision: ApprovalStatus = ApprovalStatus.APPROVED) -> None:
        self.decision = decision
        self.requests: list[dict[str, Any]] = []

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
        self.requests.append(
            {
                "task_id": task_id,
                "agent_run_id": agent_run_id,
                "tool_call_id": tool_call_id,
                "action_type": action_type,
                "summary": summary,
                "arguments": arguments,
            }
        )
        return ApprovalDecision(approval_id=uuid4(), status=self.decision)


class LocalPytestTerminal(TerminalManager):
    """Terminal double executing Python pytest inside a fake container for unit CI."""

    def __init__(self, fs: FilesystemManager) -> None:
        self.filesystem = fs
        self.docker_manager = type(
            "FakeDocker",
            (),
            {
                "validate_project_id": staticmethod(lambda pid: pid),
                "get_container_by_project": staticmethod(lambda _pid: None),
            },
        )()
        self.auto_start = False
        self.stop_on_timeout = True
        self.max_output_bytes = 1_048_576
        self.force_infra_error = False
        self.inject_secret_in_output = False
        self.commands_seen: list[list[str]] = []

    async def aexecute(self, request: ExecutionRequest, *, on_output=None) -> ExecutionResult:
        self.commands_seen.append([request.command, *request.args])
        now = datetime.now(UTC)
        if self.force_infra_error:
            from backend.tools import DockerDaemonUnavailableError

            raise DockerDaemonUnavailableError("Simulated container runtime failure")

        ws_path = self.filesystem.get_workspace_path(request.workspace_id)
        secret_prefix = "GEMINI_API_KEY=AIzaSyDummyKeyValue1234567890\n" if self.inject_secret_in_output else ""
        # Evaluate the generated calculator module + tests safely in Python to return realistic output.
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "pytest",
            "-q",
            cwd=str(ws_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        stdout = secret_prefix + out_b.decode("utf-8", errors="replace")
        stderr = err_b.decode("utf-8", errors="replace")
        if on_output is not None and stdout:
            await on_output("stdout", stdout)
        if on_output is not None and stderr:
            await on_output("stderr", stderr)
        return ExecutionResult(
            execution_id=request.execution_id,
            project_id=request.project_id,
            workspace_id=request.workspace_id,
            container_id=f"ctr-{request.workspace_id}",
            command=request.command,
            args=list(request.args),
            working_dir="/workspace",
            exit_code=proc.returncode or 0,
            stdout=stdout,
            stderr=stderr,
            started_at=now,
            completed_at=now,
            duration_ms=25,
            timed_out=False,
            status="SUCCESS" if (proc.returncode or 0) == 0 else "FAILED",
        )


def _sample_plan() -> PlannerOutput:
    return PlannerOutput(
        project_summary="Python calculator package with pytest tests",
        requirements=RequirementsSummary(
            functional=["Provide add(a, b) function"],
            technical=["Python module in src/calc.py and pytest test in tests/test_calc.py"],
        ),
        architecture_overview="Single Python module and pytest suite",
        tasks=[
            PlannedTask(
                task_id="TASK-1",
                task_title="Implement calculator and unit test",
                description="Create src/calc.py and tests/test_calc.py",
                expected_files=["src/calc.py", "tests/test_calc.py", "pytest.ini"],
                acceptance_criteria=["add(2, 3) returns 5"],
            )
        ],
    )


def _sample_arch() -> ArchitectureOutput:
    return ArchitectureOutput(
        overview=ArchitectureOverview(
            summary="Modular Python calculator",
            architectural_style="Modular script",
            confirmed_requirements=["add(2, 3) == 5"],
        ),
        components=[
            ComponentDefinition(
                component_id="COMP-CORE",
                name="Core Calculator",
                layer="backend",
                responsibility="Arithmetic functions",
            )
        ],
        modules=[
            ModuleDefinition(
                module_name="calc",
                component_id="COMP-CORE",
                responsibility="Arithmetic operations",
                files=["src/calc.py", "tests/test_calc.py", "pytest.ini"],
                mapped_task_ids=["TASK-1"],
            )
        ],
        technology_decisions=[
            TechnologyDecision(
                category="language",
                choice="Python 3",
                rationale="Requested language",
                is_confirmed_requirement=True,
            )
        ],
        directory_structure=DirectoryStructure(
            root_name="calculator",
            directories=["src", "tests"],
            key_files=["src/calc.py", "tests/test_calc.py", "pytest.ini"],
            tree_summary="calculator/ (src/, tests/)",
        ),
        task_mappings={"TASK-1": ["COMP-CORE"]},
    )


def _make_session(
    *,
    user_id: str | UUID,
    project_id: UUID,
    workspace_id: str,
    task_id: UUID,
    agent_name: AgentName,
    authorized: bool = True,
) -> TrustedExecutionSession:
    return TrustedExecutionSession(
        user_id=user_id,
        project_id=project_id,
        workspace_id=workspace_id,
        task_id=task_id,
        agent_run_id=uuid4(),
        agent_name=agent_name,
        authorized=authorized,
    )


# ---------------------------------------------------------------------------
# Integration Tests (Covering Requirements 1–17)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase6c_full_agent_debug_checkpoint_and_export_flow(tmp_path: Path) -> None:
    """Covers read-only agents, Developer create/update, Tester runtime counts,
    Debugger bug fix, retry exhaustion, Git checkpoints, secrets redaction, and ZIP export."""
    fs = FilesystemManager(workspaces_dir=tmp_path / "workspaces")
    git = GitManager(filesystem_manager=fs)
    term = LocalPytestTerminal(fs)
    testing = TestingManager(terminal_manager=term, filesystem_manager=fs)
    export = ExportManager(filesystem_manager=fs)
    lifecycle = WorkspaceLifecycleManager(
        filesystem_manager=fs,
        git_manager=git,
        terminal_manager=term,
        testing_manager=testing,
        export_manager=export,
    )
    approvals = InMemoryApprovalService(ApprovalStatus.APPROVED)
    registry = ToolRegistry(
        filesystem_manager=fs,
        terminal_manager=term,
        testing_manager=testing,
        approval_service=approvals,
        cancellation_checker=lifecycle,
        workspace_guard=lifecycle,
    )
    bridge = AgentToolBridge(
        tool_registry=registry,
        lifecycle_manager=lifecycle,
        git_manager=git,
    )

    user_id = str(uuid4())
    project_id = uuid4()
    task_id = uuid4()
    ws_id = f"proj-{uuid4().hex[:10]}"
    actor = bridge.lifecycle_manager
    await actor.initialize_workspace(
        actor=_make_session(
            user_id=user_id, project_id=project_id, workspace_id=ws_id, task_id=task_id, agent_name=AgentName.DEVELOPER
        ).to_workspace_actor(),
        access=_make_session(
            user_id=user_id, project_id=project_id, workspace_id=ws_id, task_id=task_id, agent_name=AgentName.DEVELOPER
        ).to_workspace_access(),
        initialize_git=True,
    )

    plan = _sample_plan()
    arch = _sample_arch()

    # Deliberate buggy DeveloperOutput first, then DebuggerOutput fix
    buggy_dev = DeveloperOutput(
        task_id="TASK-1",
        implementation_summary="Initial calculator with bug",
        generated_files=[
            GeneratedFile(path="pytest.ini", content="[pytest]\n", language="ini", purpose="Pytest config"),
            GeneratedFile(path="src/calc.py", content="def add(a, b):\n    return a - b\n", language="python", purpose="Buggy add"),
            GeneratedFile(path="tests/test_calc.py", content="from src.calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n", language="python", purpose="Unit test"),
        ],
    )
    fixed_dbg = DebuggingOutput(
        task_id="TASK-1",
        debugging_summary="Fixed subtraction operator in add()",
        issues=[
            DebugIssue(
                issue_id="DBG-1",
                title="add() subtracts instead of adding",
                severity="high",
                affected_files=["src/calc.py"],
                root_cause="Returned a - b",
                is_confirmed=True,
            )
        ],
        proposed_fixes=[
            ProposedFix(
                file_path="src/calc.py",
                change_type="modify",
                target_issue_ids=["DBG-1"],
                explanation="Use addition operator",
                proposed_content="def add(a, b):\n    return a + b\n",
            )
        ],
    )
    gateway = MockLLMGateway([plan, arch, buggy_dev, fixed_dbg])

    # 1. Planner & Architect run with read-only permissions
    planner_session = _make_session(user_id=user_id, project_id=project_id, workspace_id=ws_id, task_id=task_id, agent_name=AgentName.PLANNER)
    arch_session = _make_session(user_id=user_id, project_id=project_id, workspace_id=ws_id, task_id=task_id, agent_name=AgentName.ARCHITECT)
    plan_res = await PlannerAgent(gateway).execute(
        planner_session.build_agent_context(user_requirement="Build calculator", current_state=TaskStatus.PLANNING)
    )
    assert plan_res.success is True
    arch_res = await ArchitectAgent(gateway).execute(
        arch_session.build_agent_context(
            user_requirement="Build calculator",
            current_state=TaskStatus.ARCHITECTING,
            implementation_plan=plan_res.output,
        )
    )
    assert arch_res.success is True

    # Planner & Architect cannot mutate files through ToolRegistry or AgentToolBridge
    denied_write = await registry.invoke(
        ToolRequest(task_id=task_id, agent_run_id=planner_session.agent_run_id, tool_name=ToolName.CREATE_FILE, arguments={"path": "x.py", "content": "x"}, reason="read-only check"),
        AgentName.PLANNER,
        context=planner_session.to_tool_task_context(),
    )
    assert denied_write.status == ToolStatus.DENIED
    with pytest.raises(WorkspaceAuthorizationError):
        await bridge.apply_developer_output(planner_session, buggy_dev)

    # 2. Developer creates files via ToolRegistry
    dev_session = _make_session(
        user_id=user_id,
        project_id=project_id,
        workspace_id=ws_id,
        task_id=task_id,
        agent_name=AgentName.DEVELOPER,
    )
    dev_session.constraints["current_task_id"] = "TASK-1"
    dev_ctx = dev_session.build_agent_context(
        user_requirement="Build calculator",
        current_state=TaskStatus.DEVELOPING,
        implementation_plan=plan_res.output,
        architecture=arch_res.output,
    )
    dev_res = await DeveloperAgent(gateway).execute(dev_ctx)
    assert dev_res.success is True
    dev_model = DeveloperOutput.model_validate(dev_res.output)
    apply_resps = await bridge.apply_developer_output(dev_session, dev_model)
    assert all(r.status == ToolStatus.SUCCESS for r in apply_resps)

    # 3. Developer updates existing file via apply_developer_output (hits UPDATE_FILE branch)
    updated_dev = DeveloperOutput(
        task_id="TASK-1",
        implementation_summary="Add docstring while keeping bug",
        generated_files=[
            GeneratedFile(path="src/calc.py", content='"""Calc."""\ndef add(a, b):\n    return a - b\n', language="python", purpose="Calc module")
        ],
    )
    upd_resps = await bridge.apply_developer_output(dev_session, updated_dev)
    assert upd_resps[0].result.get("updated") is True

    # Git checkpoint created under trusted orchestrator control
    ckpt1 = await bridge.create_checkpoint(dev_session, label="dev-initial")
    assert ckpt1.tag.startswith("checkpoint/")

    # 4 & 5. Tester runs real pytest -> catches deliberate bug & secret redaction
    term.inject_secret_in_output = True
    tester_session = _make_session(user_id=user_id, project_id=project_id, workspace_id=ws_id, task_id=task_id, agent_name=AgentName.TESTER)
    _, fail_feedback = await bridge.run_and_evaluate_tests(tester_session, framework="pytest")
    assert fail_feedback.status == "FAILED"
    assert fail_feedback.counts_known is True
    assert fail_feedback.failed == 1
    assert fail_feedback.retry_eligible is True
    assert "AIzaSyDummyKeyValue" not in fail_feedback.stdout
    assert REDACTED_PLACEHOLDER in fail_feedback.stdout

    # 6. Debugger receives structured runtime feedback & fixes bug
    dbg_session = _make_session(user_id=user_id, project_id=project_id, workspace_id=ws_id, task_id=task_id, agent_name=AgentName.DEBUGGER)
    dbg_session.constraints["current_task_id"] = "TASK-1"
    dbg_ctx = dbg_session.build_agent_context(
        user_requirement="Build calculator",
        current_state=TaskStatus.DEBUGGING,
        implementation_plan=plan_res.output,
        architecture=arch_res.output,
        previous_agent_outputs={"developer_TASK-1": updated_dev.model_dump(mode="json")},
    )
    dbg_ctx = bridge.attach_execution_feedback_to_context(
        dbg_ctx, planned_task_id="TASK-1", runtime_feedback=fail_feedback
    )
    assert "AIzaSyDummyKeyValue" not in str(dbg_ctx.execution_history)
    dbg_agent_res = await DebuggerAgent(gateway).execute(dbg_ctx)
    assert dbg_agent_res.success is True
    dbg_model = DebuggingOutput.model_validate(dbg_agent_res.output)

    fix_resps = await bridge.apply_debugger_fixes(dbg_session, dbg_model, debug_cycle=1, max_debug_cycles=3)
    assert all(r.status == ToolStatus.SUCCESS for r in fix_resps)

    # Re-test passes
    term.inject_secret_in_output = False
    _, pass_feedback = await bridge.run_and_evaluate_tests(tester_session, framework="pytest")
    assert pass_feedback.status == "PASSED"
    assert pass_feedback.passed == 1 and pass_feedback.failed == 0

    # 7. Debugging retry exhaustion raises DebugRetryExhaustedError
    with pytest.raises(DebugRetryExhaustedError):
        await bridge.apply_debugger_fixes(dbg_session, dbg_model, debug_cycle=4, max_debug_cycles=3)

    # 8. Export integrity (ZIP + SHA-256 + secret exclusion)
    fs.create_file(ws_id, ".env", "GEMINI_API_KEY=should_never_export\n")
    export_res = await bridge.create_export(dev_session)
    assert export_res.verified is True
    with zipfile.ZipFile(export_res.archive_path, "r") as zf:
        names = set(zf.namelist())
        assert "src/calc.py" in names
        assert ".env" not in names


@pytest.mark.asyncio
async def test_phase6c_approval_isolation_infra_error_and_cancellation(tmp_path: Path) -> None:
    """Covers unauthorized sessions, human approval gating, infra error classification, and concurrency."""
    fs = FilesystemManager(workspaces_dir=tmp_path / "workspaces")
    git = GitManager(filesystem_manager=fs)
    term = LocalPytestTerminal(fs)
    testing = TestingManager(terminal_manager=term, filesystem_manager=fs)
    lifecycle = WorkspaceLifecycleManager(
        filesystem_manager=fs, git_manager=git, terminal_manager=term, testing_manager=testing
    )

    rejected_approvals = InMemoryApprovalService(ApprovalStatus.REJECTED)
    registry = ToolRegistry(
        filesystem_manager=fs,
        terminal_manager=term,
        testing_manager=testing,
        approval_service=rejected_approvals,
        cancellation_checker=lifecycle,
        workspace_guard=lifecycle,
    )
    bridge = AgentToolBridge(tool_registry=registry, lifecycle_manager=lifecycle)

    uid_a, uid_b = str(uuid4()), str(uuid4())
    proj_a, proj_b = uuid4(), uuid4()
    ws_a, ws_b = f"ws-a-{uuid4().hex[:8]}", f"ws-b-{uuid4().hex[:8]}"
    sess_a = _make_session(user_id=uid_a, project_id=proj_a, workspace_id=ws_a, task_id=uuid4(), agent_name=AgentName.DEVELOPER)
    sess_b = _make_session(user_id=uid_b, project_id=proj_b, workspace_id=ws_b, task_id=uuid4(), agent_name=AgentName.DEVELOPER)

    await asyncio.gather(
        lifecycle.initialize_workspace(actor=sess_a.to_workspace_actor(), access=sess_a.to_workspace_access(), initialize_git=False),
        lifecycle.initialize_workspace(actor=sess_b.to_workspace_actor(), access=sess_b.to_workspace_access(), initialize_git=False),
    )

    # Unauthorized session fails closed
    unauth = _make_session(user_id=uid_a, project_id=proj_a, workspace_id=ws_a, task_id=sess_a.task_id, agent_name=AgentName.DEVELOPER, authorized=False)
    with pytest.raises(WorkspaceAuthorizationError):
        await bridge.apply_developer_output(
            unauth,
            DeveloperOutput(
                task_id="T1",
                implementation_summary="Should fail closed",
                generated_files=[GeneratedFile(path="src/x.py", content="x=1", language="python", purpose="x")],
            ),
        )

    # Concurrent file creation across isolated workspaces + human approval rejection on delete
    await asyncio.gather(
        bridge.apply_developer_output(
            sess_a,
            DeveloperOutput(
                task_id="T-A",
                implementation_summary="Create A",
                generated_files=[GeneratedFile(path="src/a.py", content="A=1\n", language="python", purpose="a")],
            ),
        ),
        bridge.apply_developer_output(
            sess_b,
            DeveloperOutput(
                task_id="T-B",
                implementation_summary="Create B",
                generated_files=[GeneratedFile(path="src/b.py", content="B=2\n", language="python", purpose="b")],
            ),
        ),
    )
    assert fs.read_file(ws_a, "src/a.py")["content"] == "A=1\n"
    assert fs.read_file(ws_b, "src/b.py")["content"] == "B=2\n"

    del_resps = await bridge.apply_developer_output(
        sess_a,
        DeveloperOutput(
            task_id="T-DEL",
            implementation_summary="Attempt delete",
            generated_files=[GeneratedFile(path="src/temp.py", content="t=1\n", language="python", purpose="t")],
            changes=[ImplementationChange(file_path="src/a.py", change_type="delete", explanation="Remove a")],
        ),
    )
    assert del_resps[-1].status == ToolStatus.DENIED
    assert del_resps[-1].error is not None and del_resps[-1].error.code == "APPROVAL_DENIED"
    assert fs.read_file(ws_a, "src/a.py")["content"] == "A=1\n"

    # Infrastructure failure sets infrastructure_error=True and retry_eligible=False
    term.force_infra_error = True
    tester_a = _make_session(user_id=uid_a, project_id=proj_a, workspace_id=ws_a, task_id=sess_a.task_id, agent_name=AgentName.TESTER)
    _, infra_fb = await bridge.run_and_evaluate_tests(tester_a, framework="pytest")
    assert infra_fb.infrastructure_error is True
    assert infra_fb.retry_eligible is False
    term.force_infra_error = False

    # Cancellation stops subsequent agent writes while preserving files
    await lifecycle.cancel_task_execution(sess_a.task_id, workspace_id=ws_a, actor=sess_a.to_workspace_actor(), access=sess_a.to_workspace_access())
    blocked = await bridge.apply_developer_output(
        sess_a,
        DeveloperOutput(
            task_id="T-AFTER",
            implementation_summary="Should be cancelled",
            generated_files=[GeneratedFile(path="src/a.py", content="OVERWRITTEN", language="python", purpose="x")],
        ),
    )
    assert blocked[0].status == ToolStatus.DENIED
    assert blocked[0].error is not None and blocked[0].error.code == "TASK_CANCELLED"
    assert fs.read_file(ws_a, "src/a.py")["content"] == "A=1\n"


@pytest.mark.asyncio
async def test_phase6c_worker_and_db_cancellation_coordination(test_settings: Settings) -> None:
    """Connects Aman's TaskWorker + FastAPI task cancellation to CompositeCancellationChecker."""
    fs = FilesystemManager(workspaces_dir=test_settings.workspaces_dir)
    lifecycle = WorkspaceLifecycleManager(filesystem_manager=fs)
    _engine, session_factory = configure_database(test_settings.database_url)

    async def _db_cancelled(tid: UUID) -> bool:
        async with session_factory() as db:
            return await task_service.is_task_cancelled(db, str(tid))

    checker = CompositeCancellationChecker(lifecycle, db_is_cancelled=_db_cancelled)
    registry = ToolRegistry(
        filesystem_manager=fs,
        cancellation_checker=checker,
        workspace_guard=lifecycle,
    )
    bridge = AgentToolBridge(tool_registry=registry, lifecycle_manager=lifecycle)

    started = asyncio.Event()
    release = asyncio.Event()
    observed_denied_code: list[str] = []

    class BridgedTestOrchestrator:
        async def run_task(self, task_id: str) -> None:
            async with session_factory() as db:
                task = await task_service.get_task_by_id(db, task_id)
                assert task is not None and task.project is not None
                sess = _make_session(
                    user_id=task.project.user_id,
                    project_id=UUID(task.project.id),
                    workspace_id=task.project.workspace_id,
                    task_id=UUID(task.id),
                    agent_name=AgentName.DEVELOPER,
                )
            await lifecycle.initialize_workspace(
                actor=sess.to_workspace_actor(),
                access=sess.to_workspace_access(),
                initialize_git=False,
            )
            started.set()
            await release.wait()
            resps = await bridge.apply_developer_output(
                sess,
                DeveloperOutput(
                    task_id="T1",
                    implementation_summary="Attempt write after DB cancel",
                    generated_files=[GeneratedFile(path="src/p.py", content="x=1\n", language="python", purpose="p")],
                ),
            )
            if resps[0].error is not None:
                observed_denied_code.append(resps[0].error.code)

    app = create_app(test_settings, orchestrator=BridgedTestOrchestrator())
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            token = await register_and_get_token(client, email="phase6c-worker@deepslate.dev")
            headers = auth_header(token)
            proj = (await client.post("/api/v1/projects", json={"name": "Worker Bridge"}, headers=headers)).json()["data"]
            task_id = (
                await client.post(
                    f"/api/v1/projects/{proj['id']}/tasks",
                    json={"requirement": "Verify DB cancellation reaches ToolRegistry."},
                    headers=headers,
                )
            ).json()["data"]["task_id"]

            await asyncio.wait_for(started.wait(), timeout=2.0)
            cancel_resp = await client.post(f"/api/v1/tasks/{task_id}/cancel", headers=headers)
            assert cancel_resp.status_code == 200
            release.set()
            await asyncio.sleep(0.15)
            assert observed_denied_code == ["TASK_CANCELLED"]


# ---------------------------------------------------------------------------
# Live Docker + Git Phase 6C Integration Test
# ---------------------------------------------------------------------------


def _live_python_docker_available() -> tuple[bool, str]:
    image = os.environ.get("DEEPSLATE_TEST_PYTHON_IMAGE", "deepslate-sandbox:latest")
    try:
        client = docker.from_env()
        if not client.ping():
            return False, image
        client.images.get(image)
        return True, image
    except Exception:
        return False, image


_HAS_LIVE_PY_DOCKER, _LIVE_PY_IMAGE = _live_python_docker_available()


@pytest.mark.integration
@pytest.mark.skipif(
    not _HAS_LIVE_PY_DOCKER,
    reason="Live Docker daemon or DEEPSLATE_TEST_PYTHON_IMAGE not available",
)
@pytest.mark.asyncio
async def test_live_phase6c_agent_bridge_docker_git_and_export(
    docker_bind_workspaces_dir: Path,
) -> None:
    """Runs generated Python code & unittest inside a real Docker container via AgentToolBridge."""
    fs = FilesystemManager(workspaces_dir=docker_bind_workspaces_dir)
    git = GitManager(filesystem_manager=fs)
    docker_mgr = DockerManager(
        filesystem_manager=fs,
        default_config=ContainerConfig(image=_LIVE_PY_IMAGE, command=["sleep", "120"]),
    )
    term = TerminalManager(docker_manager=docker_mgr, filesystem_manager=fs)
    export = ExportManager(filesystem_manager=fs)
    lifecycle = WorkspaceLifecycleManager(
        filesystem_manager=fs,
        git_manager=git,
        docker_manager=docker_mgr,
        terminal_manager=term,
        export_manager=export,
    )
    registry = ToolRegistry(
        filesystem_manager=fs,
        terminal_manager=term,
        cancellation_checker=lifecycle,
        workspace_guard=lifecycle,
    )
    bridge = AgentToolBridge(tool_registry=registry, lifecycle_manager=lifecycle, git_manager=git)

    sess = _make_session(
        user_id=str(uuid4()),
        project_id=uuid4(),
        workspace_id=f"live-6c-{uuid4().hex[:8]}",
        task_id=uuid4(),
        agent_name=AgentName.DEVELOPER,
    )

    try:
        await lifecycle.initialize_workspace(
            actor=sess.to_workspace_actor(),
            access=sess.to_workspace_access(),
            initialize_git=True,
            initialize_container=True,
        )
        dev_out = DeveloperOutput(
            task_id="TASK-LIVE",
            implementation_summary="Live Docker unittest check",
            generated_files=[
                GeneratedFile(path="src/greeter.py", content="def greet(name):\n    return f'Hello, {name}'\n", language="python", purpose="Greeter"),
                GeneratedFile(
                    path="tests/test_greeter.py",
                    content="import unittest\nfrom src.greeter import greet\n\nclass T(unittest.TestCase):\n    def test_greet(self):\n        self.assertEqual(greet('DEEPSLATE'), 'Hello, DEEPSLATE')\n",
                    language="python",
                    purpose="Unit test",
                ),
            ],
        )
        resps = await bridge.apply_developer_output(sess, dev_out)
        assert all(r.status == ToolStatus.SUCCESS for r in resps)

        ckpt = await bridge.create_checkpoint(sess, label="live-pass")
        assert ckpt.tag.startswith("checkpoint/")

        cmd_resp = await bridge.execute_workspace_command(
            sess,
            command="python",
            args=["-m", "unittest", "discover", "-s", "tests"],
            timeout_seconds=30,
        )
        assert cmd_resp.status == ToolStatus.SUCCESS
        assert cmd_resp.result["exit_code"] == 0

        del_res = await lifecycle.delete_workspace(
            actor=sess.to_workspace_actor(),
            access=sess.to_workspace_access(),
        )
        assert del_res.status == "completed"
    finally:
        await docker_mgr.aremove_container(sess.workspace_id, force=True, ignore_missing=True)
