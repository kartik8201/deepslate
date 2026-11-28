"""Mocked unit tests for DebuggerAgent, DebuggingOutput, DebugIssue, and ProposedFix."""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import pytest
from pydantic import BaseModel, ValidationError

from backend.agents.context import AgentContext
from backend.agents.debugger import DebuggerAgent
from backend.agents.schemas import (
    ArchitectureOutput,
    ArchitectureOverview,
    ComponentDefinition,
    DataFlowDefinition,
    DebugIssue,
    DebuggingOutput,
    DirectoryStructure,
    InterfaceDefinition,
    ModuleDefinition,
    PlannedTask,
    PlannerOutput,
    ProposedFix,
    RequirementsSummary,
    TechnologyDecision,
)
from backend.llm.exceptions import (
    LLMAuthenticationError,
    LLMTimeoutError,
    ProviderUnavailableError,
)
from backend.llm.gateway import LLMGateway
from backend.llm.providers.base import ProviderAdapter
from backend.llm.router import ModelRouter
from backend.llm.schemas import LLMMessage, RawProviderResponse, UsageInfo
from backend.schemas.common import AgentName, TaskStatus


# ---------------------------------------------------------------------------
# Mock adapter
# ---------------------------------------------------------------------------


class MockAdapter(ProviderAdapter):
    def __init__(self, provider_name: str = "groq", responses: list[Any] | None = None) -> None:
        self.provider_name = provider_name
        self._responses = list(responses or [])
        self.calls: list[dict[str, Any]] = []

    def is_available(self) -> bool:
        return True

    async def complete(
        self,
        messages: list[LLMMessage],
        model: str,
        temperature: float,
        max_tokens: int,
        timeout: int,
        response_format: type[BaseModel] | None = None,
    ) -> RawProviderResponse:
        self.calls.append(
            {"messages": messages, "model": model, "response_format": response_format}
        )
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------


def _sample_plan() -> PlannerOutput:
    return PlannerOutput(
        project_summary="Simple FastAPI todo service.",
        requirements=RequirementsSummary(
            functional=["Create, list tasks"],
            technical=["FastAPI", "SQLite", "pytest"],
        ),
        architecture_overview="Lightweight FastAPI + SQLAlchemy.",
        tasks=[
            PlannedTask(
                task_id="TASK-1",
                task_title="Database models",
                description="Create SQLAlchemy Todo model.",
                dependencies=[],
                expected_files=["backend/models.py"],
                acceptance_criteria=[
                    "Todo table created in SQLite",
                    "Todo model has id, title, done fields",
                ],
                priority="critical",
                estimated_complexity="low",
            ),
        ],
        risks=[],
        unresolved_questions=[],
    )


def _sample_arch() -> ArchitectureOutput:
    return ArchitectureOutput(
        overview=ArchitectureOverview(
            summary="FastAPI + SQLAlchemy modular app.",
            architectural_style="Modular Monolith",
            confirmed_requirements=["FastAPI", "SQLite"],
            architectural_recommendations=["Use async SQLAlchemy"],
            security_considerations=["Validate inputs with Pydantic"],
            scalability_considerations=["SQLite WAL mode"],
        ),
        components=[
            ComponentDefinition(
                component_id="comp-db",
                name="Database",
                layer="database",
                responsibility="Persist todos.",
                dependencies=[],
            ),
        ],
        modules=[
            ModuleDefinition(
                module_name="database",
                component_id="comp-db",
                responsibility="ORM models.",
                files=["backend/models.py"],
                mapped_task_ids=["TASK-1"],
            ),
        ],
        interfaces=[
            InterfaceDefinition(
                interface_name="Todo ORM",
                interface_type="database",
                producer="comp-db",
                consumer="comp-db",
                endpoint_or_signature="class Todo(Base)",
                description="ORM model for todos table.",
            )
        ],
        data_flows=[
            DataFlowDefinition(
                flow_name="Persist todo",
                source="comp-db",
                destination="comp-db",
                protocol_or_mechanism="SQLAlchemy",
                steps=["Insert row"],
            )
        ],
        technology_decisions=[
            TechnologyDecision(
                category="orm",
                choice="SQLAlchemy 2.0",
                rationale="Async ORM.",
                is_confirmed_requirement=True,
                dependencies=["sqlalchemy", "aiosqlite"],
            ),
        ],
        directory_structure=DirectoryStructure(
            root_name="todo-app",
            directories=["backend", "tests"],
            key_files=["backend/models.py"],
            tree_summary="todo-app/\n  backend/\n  tests/",
        ),
        task_mappings={"TASK-1": ["comp-db"]},
        risks=[],
        unresolved_decisions=[],
    )


def _sample_developer_output(task_id: str = "TASK-1") -> dict[str, Any]:
    return {
        "task_id": task_id,
        "implementation_summary": "Implemented SQLAlchemy Todo model.",
        "generated_files": [
            {
                "path": "backend/models.py",
                "content": (
                    "from sqlalchemy import Column, Integer, String\n"
                    "class Todo:\n"
                    "    id = Column(Integer, primary_key=True)\n"
                    "    title = Column(String)\n"
                ),
                "language": "python",
                "purpose": "SQLAlchemy ORM model for Todo entity.",
            }
        ],
        "changes": [],
        "dependencies_required": [],
        "unresolved_issues": [],
        "implementation_notes": "",
    }


def _sample_testing_output(task_id: str = "TASK-1") -> dict[str, Any]:
    return {
        "task_id": task_id,
        "testing_summary": "Found missing DeclarativeBase inheritance and missing 'done' column.",
        "acceptance_criteria_coverage": {
            "Todo table created in SQLite": False,
            "Todo model has id, title, done fields": False,
        },
        "test_cases": [
            {
                "test_name": "test_todo_model_fields",
                "description": "Verify id, title, done fields.",
                "acceptance_criterion": "Todo model has id, title, done fields",
                "test_type": "unit",
                "expected_result": "Todo has id, title, done.",
                "test_steps": ["Inspect Todo attributes"],
                "required_fixtures": [],
            }
        ],
        "results": [
            {
                "test_name": "test_todo_model_fields",
                "status": "suspected_failure",
                "severity": "critical",
                "finding": "Todo does not inherit from DeclarativeBase and lacks 'done' column.",
                "evidence": "class Todo: has only id and title.",
                "is_verified": True,
                "recommendation": "Inherit from DeclarativeBase and add done = Column(Boolean, default=False).",
            }
        ],
        "missing_coverage": [],
        "suspected_defects": ["Missing done column", "Missing DeclarativeBase"],
        "potential_regressions": [],
        "overall_assessment": "fail",
        "testing_notes": "",
    }


def _make_context(
    task_id: str = "TASK-1",
    with_testing_output: bool = True,
    with_developer_output: bool = True,
    extra_constraints: dict[str, Any] | None = None,
) -> AgentContext:
    constraints: dict[str, Any] = {
        "current_task_id": task_id,
        "model_preference": "groq/llama-3.3-70b-versatile",
    }
    if extra_constraints:
        constraints.update(extra_constraints)

    previous: dict[str, Any] = {}
    if with_developer_output:
        previous[f"developer_{task_id}"] = _sample_developer_output(task_id)
    if with_testing_output:
        previous[f"tester_{task_id}"] = _sample_testing_output(task_id)

    return AgentContext(
        task_id=uuid4(),
        project_id=uuid4(),
        workspace_id="ws-debug-1",
        agent_run_id=uuid4(),
        user_requirement="Build a FastAPI todo service with SQLite and pytest.",
        current_state=TaskStatus.DEBUGGING,
        implementation_plan=_sample_plan().model_dump(mode="json"),
        architecture=_sample_arch().model_dump(mode="json"),
        previous_agent_outputs=previous,
        constraints=constraints,
    )


def _make_gateway(adapter: MockAdapter, max_retries: int = 2) -> LLMGateway:
    return LLMGateway(
        router=ModelRouter(adapters={adapter.provider_name: adapter}),
        max_retries=max_retries,
    )


def _valid_debugging_payload(task_id: str = "TASK-1") -> dict[str, Any]:
    return {
        "task_id": task_id,
        "debugging_summary": "Diagnosed missing DeclarativeBase inheritance and missing done field in backend/models.py.",
        "issues": [
            {
                "issue_id": "ISSUE-1",
                "title": "Todo model does not inherit DeclarativeBase",
                "severity": "critical",
                "affected_files": ["backend/models.py"],
                "root_cause": "Todo class was declared as a plain Python class instead of subclassing DeclarativeBase.",
                "evidence": "class Todo: has no base class or __tablename__.",
                "is_confirmed": True,
                "confidence": "high",
                "related_test_names": ["test_todo_model_fields"],
                "requires_human_intervention": False,
            }
        ],
        "proposed_fixes": [
            {
                "file_path": "backend/models.py",
                "change_type": "modify",
                "target_issue_ids": ["ISSUE-1"],
                "explanation": "Inherit from DeclarativeBase, define __tablename__, and add Boolean done column.",
                "proposed_content": (
                    "from sqlalchemy import Boolean, Column, Integer, String\n"
                    "from sqlalchemy.orm import DeclarativeBase\n\n"
                    "class Base(DeclarativeBase):\n    pass\n\n"
                    "class Todo(Base):\n"
                    "    __tablename__ = 'todos'\n"
                    "    id = Column(Integer, primary_key=True)\n"
                    "    title = Column(String, nullable=False)\n"
                    "    done = Column(Boolean, default=False)\n"
                ),
                "language": "python",
            }
        ],
        "unresolved_issues": [],
        "human_intervention_required": [],
        "debugging_notes": "Preserves Todo ORM interface.",
    }


# ---------------------------------------------------------------------------
# Schema validation tests
# ---------------------------------------------------------------------------


class TestDebuggingOutputSchema:
    def test_valid_schema_passes(self) -> None:
        output = DebuggingOutput.model_validate(_valid_debugging_payload())
        assert output.task_id == "TASK-1"
        assert len(output.issues) == 1
        assert len(output.proposed_fixes) == 1
        assert output.issues[0].is_confirmed is True

    def test_invalid_paths_rejected_in_proposed_fix(self) -> None:
        for bad_path in ("/etc/passwd", "../secret.py", "../../app.py", "", "   "):
            with pytest.raises(ValidationError):
                ProposedFix(
                    file_path=bad_path,
                    change_type="modify",
                    explanation="Invalid path test.",
                )

    def test_invalid_paths_rejected_in_debug_issue(self) -> None:
        for bad_path in ("/abs/file.py", "../traversal.py", ""):
            with pytest.raises(ValidationError):
                DebugIssue(
                    issue_id="ISSUE-1",
                    title="Bad file path",
                    severity="high",
                    affected_files=[bad_path],
                    root_cause="Invalid path.",
                )

    def test_duplicate_fix_targets_rejected(self) -> None:
        payload = _valid_debugging_payload()
        payload["proposed_fixes"].append(
            {
                "file_path": "backend/models.py",
                "change_type": "modify",
                "target_issue_ids": ["ISSUE-1"],
                "explanation": "Duplicate target.",
                "proposed_content": "# duplicate",
                "language": "python",
            }
        )
        with pytest.raises(ValidationError, match="Duplicate fix target"):
            DebuggingOutput.model_validate(payload)

    def test_duplicate_issue_ids_rejected(self) -> None:
        payload = _valid_debugging_payload()
        payload["issues"].append(payload["issues"][0])
        with pytest.raises(ValidationError, match="Duplicate issue_id"):
            DebuggingOutput.model_validate(payload)


# ---------------------------------------------------------------------------
# DebuggerAgent execution tests
# ---------------------------------------------------------------------------


class TestDebuggerAgent:
    async def test_successful_diagnosis_and_proposed_fixes(self) -> None:
        payload = _valid_debugging_payload("TASK-1")
        adapter = MockAdapter(
            responses=[
                RawProviderResponse(
                    content=json.dumps(payload),
                    usage=UsageInfo(prompt_tokens=450, completion_tokens=550, total_tokens=1000),
                    finish_reason="stop",
                    model="groq/llama-3.3-70b-versatile",
                )
            ]
        )
        agent = DebuggerAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(task_id="TASK-1"))

        assert result.success is True
        assert result.agent_name == AgentName.DEBUGGER
        assert result.error is None
        assert result.output["task_id"] == "TASK-1"
        assert len(result.output["issues"]) == 1
        assert len(result.output["proposed_fixes"]) == 1
        assert result.output["proposed_fixes"][0]["file_path"] == "backend/models.py"
        assert result.usage.total_tokens == 1000
        assert result.metadata.provider == "groq"

    async def test_multiple_issues_and_confirmed_vs_suspected_defects(self) -> None:
        payload = _valid_debugging_payload("TASK-1")
        payload["issues"].append(
            {
                "issue_id": "ISSUE-2",
                "title": "Potential missing title length limit",
                "severity": "low",
                "affected_files": ["backend/models.py"],
                "root_cause": "String column has no explicit max length; may be intentional for SQLite.",
                "evidence": "Column(String) used without length argument.",
                "is_confirmed": False,
                "confidence": "low",
                "related_test_names": [],
                "requires_human_intervention": True,
            }
        )
        payload["human_intervention_required"] = [
            "Confirm whether title should have a maximum length constraint."
        ]
        adapter = MockAdapter(
            responses=[
                RawProviderResponse(
                    content=json.dumps(payload),
                    model="groq/llama-3.3-70b-versatile",
                )
            ]
        )
        agent = DebuggerAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(task_id="TASK-1"))

        assert result.success is True
        issues = result.output["issues"]
        assert len(issues) == 2
        assert issues[0]["is_confirmed"] is True
        assert issues[0]["confidence"] == "high"
        assert issues[1]["is_confirmed"] is False
        assert issues[1]["confidence"] == "low"
        assert issues[1]["requires_human_intervention"] is True
        assert len(result.output["human_intervention_required"]) == 1

    async def test_task_id_mismatch_rejected(self) -> None:
        payload = _valid_debugging_payload("TASK-99")
        adapter = MockAdapter(
            responses=[
                RawProviderResponse(
                    content=json.dumps(payload),
                    model="groq/llama-3.3-70b-versatile",
                )
            ]
        )
        agent = DebuggerAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(task_id="TASK-1"))

        assert result.success is False
        assert result.error is not None
        assert "TASK-99" in result.error
        assert "TASK-1" in result.error

    async def test_missing_testing_report_fails_before_gateway(self) -> None:
        adapter = MockAdapter(responses=[])
        agent = DebuggerAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(
            _make_context(task_id="TASK-1", with_testing_output=False)
        )

        assert result.success is False
        assert result.error is not None
        assert "TestingOutput" in result.error
        assert len(adapter.calls) == 0

    async def test_missing_developer_output_fails_before_gateway(self) -> None:
        adapter = MockAdapter(responses=[])
        agent = DebuggerAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(
            _make_context(task_id="TASK-1", with_developer_output=False)
        )

        assert result.success is False
        assert result.error is not None
        assert "DeveloperOutput" in result.error
        assert len(adapter.calls) == 0

    async def test_malformed_model_response_exhausts_retries(self) -> None:
        adapter = MockAdapter(
            responses=[
                RawProviderResponse(content="not json"),
                RawProviderResponse(content='{"task_id": "TASK-1"}'),
            ]
        )
        agent = DebuggerAgent(gateway=_make_gateway(adapter, max_retries=2))
        result = await agent.execute(_make_context(task_id="TASK-1"))

        assert result.success is False
        assert result.error is not None
        assert "validation failed" in result.error.lower()
        assert len(adapter.calls) == 2

    async def test_gateway_errors_return_structured_failure(self) -> None:
        for exc in (
            LLMTimeoutError("timed out", provider="groq"),
            LLMAuthenticationError("bad key", provider="groq"),
            ProviderUnavailableError("unavailable", provider="groq"),
        ):
            adapter = MockAdapter(responses=[exc, exc])
            agent = DebuggerAgent(gateway=_make_gateway(adapter, max_retries=2))
            result = await agent.execute(_make_context(task_id="TASK-1"))

            assert result.success is False
            assert result.output == {}
            assert result.error is not None
            assert result.metadata.provider == "groq"
