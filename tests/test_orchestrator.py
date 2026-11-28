"""Mocked unit and integration tests for the DEEPSLATE MVP Orchestrator.

All LLM calls are mocked via ``LLMGateway.generate()`` — no real Ollama or
external provider calls are made. Developer file writes and Tester test runs
exercise Amrit's canonical ``ToolRegistry``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from backend.agents.schemas import (
    ArchitectureOutput,
    ArchitectureOverview,
    ComponentDefinition,
    DeveloperOutput,
    DirectoryStructure,
    GeneratedFile,
    ModuleDefinition,
    PlannedTask,
    PlannerOutput,
    RequirementsSummary,
    TechnologyDecision,
    TestCase,
    TestResult,
    TestingOutput,
)
from backend.llm.exceptions import LLMTimeoutError
from backend.llm.gateway import LLMGateway
from backend.llm.router import ModelRouter
from backend.llm.schemas import GenerateRequest, GenerateResponse, UsageInfo
from backend.orchestrator import OrchestrationEvent, Orchestrator
from backend.schemas.common import AgentName, TaskStatus, ToolName, ToolStatus
from backend.tools.filesystem import FilesystemManager
from backend.tools.registry import ToolRegistry
from backend.tools.testing import (
    AIFeedbackSummary,
    ProjectType,
    TestFramework,
    TestPlan,
    TestReport,
    TestStatus,
)


def _make_gateway() -> LLMGateway:
    return LLMGateway(router=ModelRouter(adapters={}), max_retries=1)


def _make_response(model_obj: Any) -> GenerateResponse:
    return GenerateResponse(
        content=json.dumps(model_obj.model_dump(mode="json")),
        parsed=model_obj,
        provider="mock",
        model="mock/test-model",
        usage=UsageInfo(prompt_tokens=100, completion_tokens=150, total_tokens=250),
        finish_reason="stop",
        latency_ms=10,
    )


def _planner_output() -> PlannerOutput:
    return PlannerOutput(
        project_summary="Simple math utility module with pytest unit tests.",
        requirements=RequirementsSummary(
            functional=["Add two integers"],
            technical=["Python 3.12", "pytest"],
        ),
        architecture_overview="Single math_ops module with unit tests.",
        tasks=[
            PlannedTask(
                task_id="TASK-1",
                task_title="Implement math_ops.py",
                description="Create add(a, b) in src/math_ops.py.",
                dependencies=[],
                expected_files=["src/math_ops.py"],
                acceptance_criteria=["add(2, 3) returns 5"],
                priority="high",
                estimated_complexity="low",
            )
        ],
    )


def _architecture_output() -> ArchitectureOutput:
    return ArchitectureOutput(
        overview=ArchitectureOverview(
            summary="Single-module Python package.",
            architectural_style="Modular",
            confirmed_requirements=["Python 3.12", "pytest"],
        ),
        components=[
            ComponentDefinition(
                component_id="comp-core",
                name="Core Math",
                layer="backend",
                responsibility="Arithmetic helpers.",
                dependencies=[],
            )
        ],
        modules=[
            ModuleDefinition(
                module_name="math_ops",
                component_id="comp-core",
                responsibility="Provides add().",
                files=["src/math_ops.py"],
                mapped_task_ids=["TASK-1"],
            )
        ],
        technology_decisions=[
            TechnologyDecision(
                category="language",
                choice="Python 3.12",
                rationale="Confirmed requirement",
                is_confirmed_requirement=True,
                dependencies=[],
            )
        ],
        directory_structure=DirectoryStructure(
            root_name="math-proj",
            directories=["src", "tests"],
            key_files=["src/math_ops.py"],
            tree_summary="math-proj/\n  src/math_ops.py",
        ),
        task_mappings={"TASK-1": ["comp-core"]},
    )


def _developer_output(task_id: str = "TASK-1") -> DeveloperOutput:
    return DeveloperOutput(
        task_id=task_id,
        implementation_summary="Implemented add() in src/math_ops.py.",
        generated_files=[
            GeneratedFile(
                path="src/math_ops.py",
                content="def add(a: int, b: int) -> int:\n    return a + b\n",
                language="python",
                purpose="Addition helper",
            )
        ],
    )


def _testing_output(
    task_id: str = "TASK-1",
    overall_assessment: str = "pass",
) -> TestingOutput:
    return TestingOutput(
        task_id=task_id,
        testing_summary="All criteria verified." if overall_assessment == "pass" else "Defect detected.",
        acceptance_criteria_coverage={"add(2, 3) returns 5": overall_assessment == "pass"},
        test_cases=[
            TestCase(
                test_name="test_add_positive",
                description="Verify add(2, 3) == 5",
                acceptance_criterion="add(2, 3) returns 5",
                test_type="unit",
                expected_result="5",
                test_steps=["Call add(2, 3)"],
            )
        ],
        results=[
            TestResult(
                test_name="test_add_positive",
                status="verified" if overall_assessment == "pass" else "suspected_failure",
                severity="info" if overall_assessment == "pass" else "critical",
                finding="Matches expectation." if overall_assessment == "pass" else "Wrong return value.",
                is_verified=True,
            )
        ],
        overall_assessment=overall_assessment,  # type: ignore[arg-type]
    )


class _FakeTestingManager:
    def __init__(self, *, passed: bool = True) -> None:
        self.passed = passed
        self.calls: list[dict[str, Any]] = []

    async def arun_tests(
        self,
        workspace_id: str,
        *,
        framework: TestFramework | str | None = None,
        target: str | None = None,
        timeout_seconds: int = 60,
        on_output: Any = None,
    ) -> TestReport:
        self.calls.append(
            {
                "workspace_id": workspace_id,
                "framework": framework,
                "target": target,
                "timeout_seconds": timeout_seconds,
            }
        )
        status = TestStatus.PASSED if self.passed else TestStatus.ERROR
        return TestReport(
            project_id="proj-test",
            workspace_id=workspace_id,
            project_type=ProjectType.PYTHON,
            framework=TestFramework.PYTEST,
            status=status,
            passed_overall=self.passed,
            passed=1 if self.passed else 0,
            failed=0 if self.passed else 1,
            total=1,
            duration_ms=15,
            plan=TestPlan(
                project_id="proj-test",
                workspace_id=workspace_id,
                project_type=ProjectType.PYTHON,
                framework=TestFramework.PYTEST,
            ),
            ai_feedback=AIFeedbackSummary(
                should_retry=not self.passed,
                retry_attempt=0,
                max_retries=3,
                remaining_retries=3,
                retry_exhausted=False,
                status=status,
                project_type=ProjectType.PYTHON,
                framework=TestFramework.PYTEST,
                summary="1 passed" if self.passed else "Test runner error",
            ),
        )


class TestOrchestratorMVP:
    async def test_run_task_happy_path_with_tool_registry(self, tmp_path: Path) -> None:
        gateway = _make_gateway()
        fs = FilesystemManager(workspaces_dir=tmp_path / "workspaces")
        workspace_id = "ws-orch-happy"
        fs.create_workspace(workspace_id)

        testing_mgr = _FakeTestingManager(passed=True)
        registry = ToolRegistry(
            filesystem_manager=fs,
            testing_manager=testing_mgr,  # type: ignore[arg-type]
        )

        responses = [
            _make_response(_planner_output()),
            _make_response(_architecture_output()),
            _make_response(_developer_output()),
            _make_response(_testing_output(overall_assessment="pass")),
        ]
        events: list[OrchestrationEvent] = []

        async def fake_generate(request: GenerateRequest) -> GenerateResponse:
            return responses.pop(0)

        orchestrator = Orchestrator(gateway=gateway, tool_registry=registry)
        with (
            patch.object(gateway, "generate", side_effect=fake_generate),
            patch("litellm.acompletion", side_effect=AssertionError("Real LLM call attempted!")),
        ):
            result = await orchestrator.run_task(
                user_requirement="Build a math utility module with add(a, b) and pytest tests.",
                project_id=uuid4(),
                task_id=uuid4(),
                workspace_id=workspace_id,
                progress_callback=events.append,
            )

        assert result.success is True
        assert result.final_status == TaskStatus.COMPLETED
        assert result.errors == []
        assert [r.agent_name for r in result.agent_results] == [
            AgentName.PLANNER,
            AgentName.ARCHITECT,
            AgentName.DEVELOPER,
            AgentName.TESTER,
        ]
        assert result.total_usage.total_tokens == 1000
        assert result.total_latency_ms == 40
        assert "TASK-1" in result.developer_outputs
        assert "TASK-1" in result.testing_outputs

        # Canonical ToolRegistry wrote Developer's file to workspace and ran Tester's tests
        written = fs.read_file(workspace_id, "src/math_ops.py")
        assert "def add(a: int, b: int) -> int:" in written["content"]
        assert len(testing_mgr.calls) == 1
        assert len(result.tool_responses) == 2
        assert all(tr.status == ToolStatus.SUCCESS for tr in result.tool_responses)

        # Shared AgentContext and progress events populated
        assert result.context is not None
        assert result.context.implementation_plan is not None
        assert result.context.architecture is not None
        assert "planner" in result.context.previous_agent_outputs
        assert "architect" in result.context.previous_agent_outputs
        assert "developer_TASK-1" in result.context.previous_agent_outputs
        assert "tester_TASK-1" in result.context.previous_agent_outputs
        assert len(result.execution_history) == 6  # 4 agents + 2 tool calls

        event_types = [e.event_type for e in events]
        assert event_types[0] == "pipeline.started"
        assert event_types[-1] == "pipeline.completed"
        assert "tool.completed" in event_types

    async def test_planner_failure_halts_pipeline(self) -> None:
        gateway = _make_gateway()
        orchestrator = Orchestrator(gateway=gateway)
        events: list[OrchestrationEvent] = []

        with (
            patch.object(
                gateway,
                "generate",
                new=AsyncMock(side_effect=LLMTimeoutError("timeout", provider="mock")),
            ),
            patch("litellm.acompletion", side_effect=AssertionError("Real LLM call attempted!")),
        ):
            result = await orchestrator.run_task(
                user_requirement="Build a service.",
                project_id=uuid4(),
                task_id=uuid4(),
                workspace_id="ws-fail-plan",
                progress_callback=events.append,
            )

        assert result.success is False
        assert result.final_status == TaskStatus.FAILED
        assert len(result.agent_results) == 1
        assert result.agent_results[0].agent_name == AgentName.PLANNER
        assert result.errors
        assert events[-1].event_type == "pipeline.failed"

    async def test_architect_failure_halts_after_planner(self) -> None:
        gateway = _make_gateway()
        orchestrator = Orchestrator(gateway=gateway)
        calls = 0

        async def fake_generate(request: GenerateRequest) -> GenerateResponse:
            nonlocal calls
            calls += 1
            if calls == 1:
                return _make_response(_planner_output())
            raise LLMTimeoutError("architect timeout", provider="mock")

        with (
            patch.object(gateway, "generate", side_effect=fake_generate),
            patch("litellm.acompletion", side_effect=AssertionError("Real LLM call attempted!")),
        ):
            result = await orchestrator.run_task(
                user_requirement="Build a service.",
                project_id=uuid4(),
                task_id=uuid4(),
                workspace_id="ws-fail-arch",
            )

        assert result.success is False
        assert result.final_status == TaskStatus.FAILED
        assert [r.agent_name for r in result.agent_results] == [
            AgentName.PLANNER,
            AgentName.ARCHITECT,
        ]

    async def test_tester_assessment_fail_returns_failed(self, tmp_path: Path) -> None:
        gateway = _make_gateway()
        fs = FilesystemManager(workspaces_dir=tmp_path / "workspaces")
        workspace_id = "ws-test-fail"
        fs.create_workspace(workspace_id)
        registry = ToolRegistry(filesystem_manager=fs)

        responses = [
            _make_response(_planner_output()),
            _make_response(_architecture_output()),
            _make_response(_developer_output()),
            _make_response(_testing_output(overall_assessment="fail")),
        ]

        async def fake_generate(request: GenerateRequest) -> GenerateResponse:
            return responses.pop(0)

        orchestrator = Orchestrator(gateway=gateway, tool_registry=registry)
        with (
            patch.object(gateway, "generate", side_effect=fake_generate),
            patch("litellm.acompletion", side_effect=AssertionError("Real LLM call attempted!")),
        ):
            result = await orchestrator.run_task(
                user_requirement="Build a math module.",
                project_id=uuid4(),
                task_id=uuid4(),
                workspace_id=workspace_id,
            )

        assert result.success is False
        assert result.final_status == TaskStatus.FAILED
        assert any("TesterAgent reported failure" in err for err in result.errors)

    async def test_tool_registry_failure_fails_pipeline(self, tmp_path: Path) -> None:
        gateway = _make_gateway()
        fs = FilesystemManager(workspaces_dir=tmp_path / "workspaces")
        workspace_id = "ws-tool-fail"
        fs.create_workspace(workspace_id)
        testing_mgr = _FakeTestingManager(passed=False)
        registry = ToolRegistry(
            filesystem_manager=fs,
            testing_manager=testing_mgr,  # type: ignore[arg-type]
        )

        responses = [
            _make_response(_planner_output()),
            _make_response(_architecture_output()),
            _make_response(_developer_output()),
            _make_response(_testing_output(overall_assessment="pass")),
        ]

        async def fake_generate(request: GenerateRequest) -> GenerateResponse:
            return responses.pop(0)

        orchestrator = Orchestrator(gateway=gateway, tool_registry=registry)
        with (
            patch.object(gateway, "generate", side_effect=fake_generate),
            patch("litellm.acompletion", side_effect=AssertionError("Real LLM call attempted!")),
        ):
            result = await orchestrator.run_task(
                user_requirement="Build a math module.",
                project_id=uuid4(),
                task_id=uuid4(),
                workspace_id=workspace_id,
            )

        assert result.success is False
        assert result.final_status == TaskStatus.FAILED
        assert any("run_tests failed" in err for err in result.errors)

    async def test_cancellation_between_agents(self) -> None:
        gateway = _make_gateway()
        orchestrator = Orchestrator(gateway=gateway)
        cancelled = False
        events: list[OrchestrationEvent] = []

        async def fake_generate(request: GenerateRequest) -> GenerateResponse:
            nonlocal cancelled
            cancelled = True
            return _make_response(_planner_output())

        async def async_cancel_check() -> bool:
            return cancelled

        async def async_progress(event: OrchestrationEvent) -> None:
            events.append(event)

        with (
            patch.object(gateway, "generate", side_effect=fake_generate),
            patch("litellm.acompletion", side_effect=AssertionError("Real LLM call attempted!")),
        ):
            result = await orchestrator.run_task(
                user_requirement="Build a math module.",
                project_id=uuid4(),
                task_id=uuid4(),
                workspace_id="ws-cancel",
                progress_callback=async_progress,
                cancellation_check=async_cancel_check,
            )

        assert result.success is False
        assert result.final_status == TaskStatus.CANCELLED
        assert [r.agent_name for r in result.agent_results] == [AgentName.PLANNER]
        assert events[-1].event_type == "pipeline.cancelled"

    async def test_invalid_agent_output_fails_explicitly(self) -> None:
        gateway = _make_gateway()
        orchestrator = Orchestrator(gateway=gateway)

        bad_response = GenerateResponse(
            content="not valid json",
            parsed=None,
            provider="mock",
            model="mock/test-model",
            usage=UsageInfo(prompt_tokens=10, completion_tokens=10, total_tokens=20),
            finish_reason="stop",
            latency_ms=5,
        )

        with (
            patch.object(gateway, "generate", new=AsyncMock(return_value=bad_response)),
            patch("litellm.acompletion", side_effect=AssertionError("Real LLM call attempted!")),
        ):
            result = await orchestrator.run_task(
                user_requirement="Build a math module.",
                project_id=uuid4(),
                task_id=uuid4(),
                workspace_id="ws-invalid",
            )

        assert result.success is False
        assert result.final_status == TaskStatus.FAILED
        assert result.errors
