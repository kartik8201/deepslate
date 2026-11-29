"""Mocked multi-agent pipeline integration tests (Planner -> Architect -> Developer -> Tester -> Debugger).

All LLM calls are mocked at ``LLMGateway.generate()`` — no real provider, API key,
or local Ollama server is ever invoked.
"""

from __future__ import annotations

import json
import posixpath
from collections import deque
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError

from backend.agents.architect import ArchitectAgent
from backend.agents.context import AgentContext
from backend.agents.debugger import DebuggerAgent
from backend.agents.developer import DeveloperAgent
from backend.agents.planner import PlannerAgent
from backend.agents.schemas import (
    ArchitectureOutput,
    ArchitectureOverview,
    ComponentDefinition,
    DataFlowDefinition,
    DebugIssue,
    DebuggingOutput,
    DeveloperOutput,
    DirectoryStructure,
    GeneratedFile,
    InterfaceDefinition,
    ModuleDefinition,
    PlannedTask,
    PlannerOutput,
    ProposedFix,
    RequirementsSummary,
    TechnologyDecision,
    TestCase,
    TestResult,
    TestingOutput,
)
from backend.agents.tester import TesterAgent
from backend.llm.exceptions import LLMTimeoutError
from backend.llm.gateway import LLMGateway
from backend.llm.router import ModelRouter
from backend.llm.schemas import GenerateRequest, GenerateResponse, UsageInfo
from backend.schemas.common import AgentName, TaskStatus


def _make_gateway_with_no_adapters() -> LLMGateway:
    """Create an LLMGateway with zero real provider adapters."""
    return LLMGateway(router=ModelRouter(adapters={}), max_retries=2)


def _assert_safe_relative_path(path: str) -> None:
    assert path and path.strip()
    norm = path.strip().replace("\\", "/")
    assert not posixpath.isabs(norm), f"Unsafe absolute path: {path}"
    assert not posixpath.normpath(norm).startswith(".."), f"Unsafe traversal path: {path}"


def _build_planner_output() -> PlannerOutput:
    # Deliberately place TASK-2 before TASK-1 to verify PlannerAgent topological reordering.
    return PlannerOutput(
        project_summary="FastAPI notes service with SQLite persistence and pytest coverage.",
        requirements=RequirementsSummary(
            functional=["Create a note", "List all notes"],
            technical=["FastAPI", "SQLAlchemy 2.0", "SQLite", "pytest"],
        ),
        architecture_overview="Modular FastAPI app with ORM models and REST routes.",
        tasks=[
            PlannedTask(
                task_id="TASK-2",
                task_title="Implement Notes REST routes",
                description="Add POST /notes and GET /notes endpoints.",
                dependencies=["TASK-1"],
                expected_files=["backend/routes.py"],
                acceptance_criteria=[
                    "POST /notes returns 201 and persists note",
                    "GET /notes returns 200 with list of notes",
                ],
                priority="high",
                estimated_complexity="medium",
            ),
            PlannedTask(
                task_id="TASK-1",
                task_title="Create Note ORM model",
                description="Define SQLAlchemy Note model and table.",
                dependencies=[],
                expected_files=["backend/models.py"],
                acceptance_criteria=[
                    "Note table created in SQLite",
                    "Note model has id, title, content fields",
                ],
                priority="critical",
                estimated_complexity="low",
            ),
        ],
        risks=["No authentication specified for notes endpoints."],
        unresolved_questions=["Should note titles have a max length?"],
    )


def _build_architecture_output() -> ArchitectureOutput:
    return ArchitectureOutput(
        overview=ArchitectureOverview(
            summary="Modular FastAPI + SQLAlchemy backend.",
            architectural_style="Modular Monolith",
            confirmed_requirements=["FastAPI", "SQLAlchemy 2.0", "SQLite", "pytest"],
            architectural_recommendations=["Use async SQLAlchemy sessions"],
            security_considerations=["Validate request bodies with Pydantic"],
            scalability_considerations=["SQLite WAL mode for concurrent reads"],
        ),
        components=[
            ComponentDefinition(
                component_id="comp-db",
                name="Database Layer",
                layer="database",
                responsibility="SQLite persistence via SQLAlchemy ORM.",
                dependencies=[],
            ),
            ComponentDefinition(
                component_id="comp-api",
                name="REST API Layer",
                layer="backend",
                responsibility="Serve FastAPI endpoints for notes.",
                dependencies=["comp-db"],
            ),
        ],
        modules=[
            ModuleDefinition(
                module_name="notes_models",
                component_id="comp-db",
                responsibility="Note ORM model.",
                files=["backend/models.py"],
                mapped_task_ids=["TASK-1"],
            ),
            ModuleDefinition(
                module_name="notes_routes",
                component_id="comp-api",
                responsibility="Notes CRUD endpoints.",
                files=["backend/routes.py"],
                mapped_task_ids=["TASK-2"],
            ),
        ],
        interfaces=[
            InterfaceDefinition(
                interface_name="Notes REST API",
                interface_type="rest",
                producer="comp-api",
                consumer="comp-api",
                endpoint_or_signature="POST /notes, GET /notes",
                request_schema="NoteCreate",
                response_schema="NoteResponse",
                description="Create and list notes.",
            )
        ],
        data_flows=[
            DataFlowDefinition(
                flow_name="Create Note",
                source="comp-api",
                destination="comp-db",
                protocol_or_mechanism="SQLAlchemy",
                steps=["Validate payload", "Insert Note row", "Return NoteResponse"],
            )
        ],
        technology_decisions=[
            TechnologyDecision(
                category="framework",
                choice="FastAPI",
                rationale="Confirmed requirement.",
                is_confirmed_requirement=True,
                dependencies=["fastapi", "uvicorn"],
            ),
            TechnologyDecision(
                category="orm",
                choice="SQLAlchemy 2.0",
                rationale="Confirmed requirement.",
                is_confirmed_requirement=True,
                dependencies=["sqlalchemy", "aiosqlite"],
            ),
        ],
        directory_structure=DirectoryStructure(
            root_name="notes-service",
            directories=["backend", "tests"],
            key_files=["backend/models.py", "backend/routes.py"],
            tree_summary="notes-service/\n  backend/\n  tests/",
        ),
        task_mappings={
            "TASK-1": ["comp-db"],
            "TASK-2": ["comp-api"],
        },
        risks=[],
        unresolved_decisions=[],
    )


def _build_developer_output(task_id: str = "TASK-1") -> DeveloperOutput:
    return DeveloperOutput(
        task_id=task_id,
        implementation_summary="Implemented Note ORM model in backend/models.py.",
        generated_files=[
            GeneratedFile(
                path="backend/models.py",
                content=(
                    "from sqlalchemy import Column, Integer, String\n"
                    "class Note:\n"
                    "    id = Column(Integer, primary_key=True)\n"
                    "    title = Column(String, nullable=False)\n"
                ),
                language="python",
                purpose="Note ORM model definition.",
            )
        ],
        changes=[],
        dependencies_required=["sqlalchemy"],
        unresolved_issues=[],
        implementation_notes="Initial Note model draft.",
    )


def _build_testing_output(task_id: str = "TASK-1") -> TestingOutput:
    return TestingOutput(
        task_id=task_id,
        testing_summary="Detected missing DeclarativeBase inheritance and missing content column.",
        acceptance_criteria_coverage={
            "Note table created in SQLite": False,
            "Note model has id, title, content fields": False,
        },
        test_cases=[
            TestCase(
                test_name="test_note_table_and_fields",
                description="Verify Note inherits DeclarativeBase and defines id, title, content.",
                acceptance_criterion="Note model has id, title, content fields",
                test_type="unit",
                expected_result="Note has __tablename__ and id, title, content columns.",
                test_steps=["Inspect Note class hierarchy and columns."],
                required_fixtures=[],
            )
        ],
        results=[
            TestResult(
                test_name="test_note_table_and_fields",
                status="suspected_failure",
                severity="critical",
                finding="Note does not inherit from DeclarativeBase and lacks 'content' column.",
                evidence="class Note: defines only id and title.",
                is_verified=True,
                recommendation="Subclass DeclarativeBase and add content = Column(String, nullable=False).",
            )
        ],
        missing_coverage=[],
        suspected_defects=["Missing DeclarativeBase", "Missing content column"],
        potential_regressions=[],
        overall_assessment="fail",
        testing_notes="Requires fix before running integration tests.",
    )


def _build_debugging_output(task_id: str = "TASK-1") -> DebuggingOutput:
    return DebuggingOutput(
        task_id=task_id,
        debugging_summary="Diagnosed missing DeclarativeBase and missing content column in backend/models.py.",
        issues=[
            DebugIssue(
                issue_id="ISSUE-1",
                title="Note model missing DeclarativeBase and content column",
                severity="critical",
                affected_files=["backend/models.py"],
                root_cause="Note was declared as a plain class without DeclarativeBase or content field.",
                evidence="class Note: only has id and title.",
                is_confirmed=True,
                confidence="high",
                related_test_names=["test_note_table_and_fields"],
                requires_human_intervention=False,
            ),
            DebugIssue(
                issue_id="ISSUE-2",
                title="Title max length unspecified",
                severity="low",
                affected_files=["backend/models.py"],
                root_cause="No max length specified in requirements.",
                evidence="title = Column(String, nullable=False)",
                is_confirmed=False,
                confidence="low",
                related_test_names=[],
                requires_human_intervention=True,
            ),
        ],
        proposed_fixes=[
            ProposedFix(
                file_path="backend/models.py",
                change_type="modify",
                target_issue_ids=["ISSUE-1"],
                explanation="Inherit from DeclarativeBase, add __tablename__, and add content column.",
                proposed_content=(
                    "from sqlalchemy import Column, Integer, String\n"
                    "from sqlalchemy.orm import DeclarativeBase\n\n"
                    "class Base(DeclarativeBase):\n    pass\n\n"
                    "class Note(Base):\n"
                    "    __tablename__ = 'notes'\n"
                    "    id = Column(Integer, primary_key=True)\n"
                    "    title = Column(String, nullable=False)\n"
                    "    content = Column(String, nullable=False)\n"
                ),
                language="python",
            )
        ],
        unresolved_issues=[],
        human_intervention_required=["Confirm whether Note.title needs a max length limit."],
        debugging_notes="Preserves architecture and task boundaries.",
    )


def _make_response(model_obj: Any, model_name: str = "mock/test-model") -> GenerateResponse:
    return GenerateResponse(
        content=json.dumps(model_obj.model_dump(mode="json")),
        parsed=model_obj,
        provider="mock",
        model=model_name,
        usage=UsageInfo(prompt_tokens=120, completion_tokens=180, total_tokens=300),
        finish_reason="stop",
        latency_ms=12,
    )


class TestMockedMultiAgentPipeline:
    async def test_full_five_agent_pipeline_happy_path(self) -> None:
        """Exercise Planner -> Architect -> Developer -> Tester -> Debugger with mocked LLMGateway.generate()."""
        gateway = _make_gateway_with_no_adapters()
        responses = [
            _make_response(_build_planner_output()),
            _make_response(_build_architecture_output()),
            _make_response(_build_developer_output("TASK-1")),
            _make_response(_build_testing_output("TASK-1")),
            _make_response(_build_debugging_output("TASK-1")),
        ]

        async def fake_generate(request: GenerateRequest) -> GenerateResponse:
            return responses.pop(0)

        project_id = uuid4()
        task_uuid = uuid4()
        requirement = (
            "Build a FastAPI notes service with SQLite persistence using SQLAlchemy "
            "and pytest unit tests."
        )

        with (
            patch.object(gateway, "generate", side_effect=fake_generate) as mock_generate,
            patch("litellm.acompletion", side_effect=AssertionError("Real LLM call attempted!")),
        ):
            # 1. PlannerAgent
            planner = PlannerAgent(gateway=gateway)
            planner_ctx = AgentContext(
                task_id=task_uuid,
                project_id=project_id,
                workspace_id="ws-mock-pipeline",
                agent_run_id=uuid4(),
                user_requirement=requirement,
                current_state=TaskStatus.PLANNING,
            )
            planner_result = await planner.execute(planner_ctx)
            assert planner_result.success is True
            assert planner_result.agent_name == AgentName.PLANNER

            plan = PlannerOutput.model_validate(planner_result.output)
            # Verify topological dependency ordering (TASK-1 before TASK-2)
            assert [t.task_id for t in plan.tasks] == ["TASK-1", "TASK-2"]
            # Verify dependency references and acyclic DAG
            valid_task_ids = {t.task_id for t in plan.tasks}
            adj: dict[str, list[str]] = {tid: [] for tid in valid_task_ids}
            in_deg: dict[str, int] = {tid: 0 for tid in valid_task_ids}
            for t in plan.tasks:
                for dep in t.dependencies:
                    assert dep in valid_task_ids
                    adj[dep].append(t.task_id)
                    in_deg[t.task_id] += 1
            q = deque(tid for tid, d in in_deg.items() if d == 0)
            visited = 0
            while q:
                cur = q.popleft()
                visited += 1
                for nxt in adj[cur]:
                    in_deg[nxt] -= 1
                    if in_deg[nxt] == 0:
                        q.append(nxt)
            assert visited == len(plan.tasks)

            # 2. ArchitectAgent
            architect = ArchitectAgent(gateway=gateway)
            architect_ctx = AgentContext(
                task_id=task_uuid,
                project_id=project_id,
                workspace_id="ws-mock-pipeline",
                agent_run_id=uuid4(),
                user_requirement=requirement,
                current_state=TaskStatus.ARCHITECTING,
                implementation_plan=planner_result.output,
                previous_agent_outputs={"planner": planner_result.output},
            )
            arch_result = await architect.execute(architect_ctx)
            assert arch_result.success is True
            assert arch_result.agent_name == AgentName.ARCHITECT

            arch = ArchitectureOutput.model_validate(arch_result.output)
            valid_comps = {c.component_id for c in arch.components}
            for tid, comps in arch.task_mappings.items():
                assert tid in valid_task_ids
                for cid in comps:
                    assert cid in valid_comps
            mapped_in_modules = {
                tid for mod in arch.modules for tid in mod.mapped_task_ids
            }
            assert valid_task_ids <= (set(arch.task_mappings.keys()) | mapped_in_modules)

            # 3. DeveloperAgent (TASK-1)
            developer = DeveloperAgent(gateway=gateway)
            dev_ctx = AgentContext(
                task_id=task_uuid,
                project_id=project_id,
                workspace_id="ws-mock-pipeline",
                agent_run_id=uuid4(),
                user_requirement=requirement,
                current_state=TaskStatus.DEVELOPING,
                implementation_plan=planner_result.output,
                architecture=arch_result.output,
                previous_agent_outputs={
                    "planner": planner_result.output,
                    "architect": arch_result.output,
                },
                constraints={"current_task_id": "TASK-1"},
            )
            dev_result = await developer.execute(dev_ctx)
            assert dev_result.success is True
            assert dev_result.agent_name == AgentName.DEVELOPER

            dev_out = DeveloperOutput.model_validate(dev_result.output)
            assert dev_out.task_id == "TASK-1"
            for gf in dev_out.generated_files:
                _assert_safe_relative_path(gf.path)
            for ch in dev_out.changes:
                _assert_safe_relative_path(ch.file_path)

            # 4. TesterAgent (TASK-1)
            tester = TesterAgent(gateway=gateway)
            tester_ctx = AgentContext(
                task_id=task_uuid,
                project_id=project_id,
                workspace_id="ws-mock-pipeline",
                agent_run_id=uuid4(),
                user_requirement=requirement,
                current_state=TaskStatus.TESTING,
                implementation_plan=planner_result.output,
                architecture=arch_result.output,
                previous_agent_outputs={
                    "planner": planner_result.output,
                    "architect": arch_result.output,
                    "developer_TASK-1": dev_result.output,
                },
                constraints={"current_task_id": "TASK-1"},
            )
            tester_result = await tester.execute(tester_ctx)
            assert tester_result.success is True
            assert tester_result.agent_name == AgentName.TESTER

            test_out = TestingOutput.model_validate(tester_result.output)
            assert test_out.task_id == "TASK-1"
            assert test_out.overall_assessment == "fail"
            assert len(test_out.test_cases) >= 1

            # 5. DebuggerAgent (TASK-1)
            debugger = DebuggerAgent(gateway=gateway)
            debugger_ctx = AgentContext(
                task_id=task_uuid,
                project_id=project_id,
                workspace_id="ws-mock-pipeline",
                agent_run_id=uuid4(),
                user_requirement=requirement,
                current_state=TaskStatus.DEBUGGING,
                implementation_plan=planner_result.output,
                architecture=arch_result.output,
                previous_agent_outputs={
                    "planner": planner_result.output,
                    "architect": arch_result.output,
                    "developer_TASK-1": dev_result.output,
                    "tester_TASK-1": tester_result.output,
                },
                constraints={"current_task_id": "TASK-1"},
            )
            debugger_result = await debugger.execute(debugger_ctx)
            assert debugger_result.success is True
            assert debugger_result.agent_name == AgentName.DEBUGGER

            debug_out = DebuggingOutput.model_validate(debugger_result.output)
            assert debug_out.task_id == "TASK-1"
            assert len(debug_out.issues) == 2
            assert debug_out.issues[0].is_confirmed is True
            assert debug_out.issues[1].is_confirmed is False
            for fix in debug_out.proposed_fixes:
                _assert_safe_relative_path(fix.file_path)

            # Exactly 5 mocked gateway invocations; no real provider calls
            assert mock_generate.call_count == 5

    async def test_pipeline_stops_on_inconsistent_architecture_task_mapping(self) -> None:
        """ArchitectAgent must fail if a planned task_id is omitted from ArchitectureOutput."""
        gateway = _make_gateway_with_no_adapters()
        plan = _build_planner_output()
        bad_arch = _build_architecture_output().model_copy(
            update={
                "task_mappings": {"TASK-1": ["comp-db"]},
                "modules": [
                    ModuleDefinition(
                        module_name="notes_models",
                        component_id="comp-db",
                        responsibility="Note ORM model.",
                        files=["backend/models.py"],
                        mapped_task_ids=["TASK-1"],
                    )
                ],
            }
        )

        with (
            patch.object(gateway, "generate", new=AsyncMock(return_value=_make_response(bad_arch))),
            patch("litellm.acompletion", side_effect=AssertionError("Real LLM call attempted!")),
        ):
            architect = ArchitectAgent(gateway=gateway)
            ctx = AgentContext(
                task_id=uuid4(),
                project_id=uuid4(),
                workspace_id="ws-mock-pipeline",
                agent_run_id=uuid4(),
                user_requirement="Build notes service.",
                current_state=TaskStatus.ARCHITECTING,
                implementation_plan=plan.model_dump(mode="json"),
            )
            result = await architect.execute(ctx)

        assert result.success is False
        assert result.error is not None
        assert "TASK-2" in result.error

    def test_unsafe_generated_and_fix_paths_rejected(self) -> None:
        """Schema validation rejects absolute and traversal paths in DeveloperOutput and DebuggingOutput."""
        for bad_path in ("/etc/passwd", "../outside.py", "a/../../escape.py", ""):
            with pytest.raises(ValidationError):
                GeneratedFile(
                    path=bad_path,
                    content="x",
                    language="python",
                    purpose="bad path",
                )
            with pytest.raises(ValidationError):
                ProposedFix(
                    file_path=bad_path,
                    change_type="modify",
                    explanation="bad path",
                )

    async def test_pipeline_handles_gateway_timeout_and_missing_upstream_context(self) -> None:
        """Gateway errors return structured failure; missing TestingOutput fails before gateway."""
        gateway = _make_gateway_with_no_adapters()
        plan = _build_planner_output().model_dump(mode="json")
        arch = _build_architecture_output().model_dump(mode="json")
        dev = _build_developer_output("TASK-1").model_dump(mode="json")

        # 1. Gateway timeout returns structured failure
        with (
            patch.object(
                gateway,
                "generate",
                new=AsyncMock(side_effect=LLMTimeoutError("timed out", provider="mock")),
            ),
            patch("litellm.acompletion", side_effect=AssertionError("Real LLM call attempted!")),
        ):
            planner = PlannerAgent(gateway=gateway)
            timeout_res = await planner.execute(
                AgentContext(
                    task_id=uuid4(),
                    project_id=uuid4(),
                    workspace_id="ws-mock-pipeline",
                    agent_run_id=uuid4(),
                    user_requirement="Build a notes API.",
                    current_state=TaskStatus.PLANNING,
                )
            )
            assert timeout_res.success is False
            assert timeout_res.output == {}
            assert timeout_res.error is not None
            assert "timed out" in timeout_res.error

        # 2. Missing TestingOutput fails before calling gateway
        with (
            patch.object(gateway, "generate", new=AsyncMock()) as mock_gen,
            patch("litellm.acompletion", side_effect=AssertionError("Real LLM call attempted!")),
        ):
            debugger = DebuggerAgent(gateway=gateway)
            missing_res = await debugger.execute(
                AgentContext(
                    task_id=uuid4(),
                    project_id=uuid4(),
                    workspace_id="ws-mock-pipeline",
                    agent_run_id=uuid4(),
                    user_requirement="Build a notes API.",
                    current_state=TaskStatus.DEBUGGING,
                    implementation_plan=plan,
                    architecture=arch,
                    previous_agent_outputs={"developer_TASK-1": dev},
                    constraints={"current_task_id": "TASK-1"},
                )
            )
            assert missing_res.success is False
            assert "TestingOutput" in (missing_res.error or "")
            assert mock_gen.call_count == 0
