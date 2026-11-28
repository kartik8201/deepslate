"""Mocked unit tests for TesterAgent, TestingOutput, TestCase, and TestResult."""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import pytest
from pydantic import BaseModel, ValidationError

from backend.agents.context import AgentContext
from backend.agents.schemas import (
    ArchitectureOutput,
    ArchitectureOverview,
    ComponentDefinition,
    DataFlowDefinition,
    DirectoryStructure,
    DeveloperOutput,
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
from backend.agents.tester import TesterAgent
from backend.llm.exceptions import LLMAuthenticationError, LLMTimeoutError, ProviderUnavailableError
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
        self.calls.append({"messages": messages, "model": model, "response_format": response_format})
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
            functional=["Create todo", "List todos", "Delete todo"],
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
            PlannedTask(
                task_id="TASK-2",
                task_title="REST routes",
                description="Implement CRUD endpoints.",
                dependencies=["TASK-1"],
                expected_files=["backend/routes.py"],
                acceptance_criteria=["GET /todos returns 200", "POST /todos creates a record"],
                priority="high",
                estimated_complexity="medium",
            ),
        ],
        risks=[],
        unresolved_questions=[],
    )


def _sample_developer_output(task_id: str = "TASK-1") -> dict[str, Any]:
    return {
        "task_id": task_id,
        "implementation_summary": "Implemented SQLAlchemy Todo model.",
        "generated_files": [
            {
                "path": "backend/models.py",
                "content": (
                    "from sqlalchemy import Column, Integer, String, Boolean\n"
                    "from sqlalchemy.orm import DeclarativeBase\n\n"
                    "class Base(DeclarativeBase):\n    pass\n\n"
                    "class Todo(Base):\n"
                    "    __tablename__ = 'todos'\n"
                    "    id = Column(Integer, primary_key=True)\n"
                    "    title = Column(String, nullable=False)\n"
                    "    done = Column(Boolean, default=False)\n"
                ),
                "language": "python",
                "purpose": "SQLAlchemy ORM model for Todo entity.",
            }
        ],
        "changes": [],
        "dependencies_required": ["sqlalchemy", "aiosqlite"],
        "unresolved_issues": [],
        "implementation_notes": "Used declarative base.",
    }


def _make_context(
    task_id: str = "TASK-1",
    plan: PlannerOutput | None = None,
    with_developer_output: bool = True,
    extra_constraints: dict[str, Any] | None = None,
    extra_previous_outputs: dict[str, Any] | None = None,
) -> AgentContext:
    p = plan or _sample_plan()
    constraints: dict[str, Any] = {
        "current_task_id": task_id,
        "model_preference": "groq/llama-3.3-70b-versatile",
    }
    if extra_constraints:
        constraints.update(extra_constraints)

    previous: dict[str, Any] = {}
    if with_developer_output:
        previous[f"developer_{task_id}"] = _sample_developer_output(task_id)
    if extra_previous_outputs:
        previous.update(extra_previous_outputs)

    return AgentContext(
        task_id=uuid4(),
        project_id=uuid4(),
        workspace_id="ws-test-1",
        agent_run_id=uuid4(),
        user_requirement="Build a FastAPI todo service with SQLite and pytest.",
        current_state=TaskStatus.TESTING,
        implementation_plan=p.model_dump(mode="json"),
        previous_agent_outputs=previous,
        constraints=constraints,
    )


def _make_gateway(adapter: MockAdapter, max_retries: int = 2) -> LLMGateway:
    return LLMGateway(
        router=ModelRouter(adapters={adapter.provider_name: adapter}),
        max_retries=max_retries,
    )


def _valid_testing_payload(task_id: str = "TASK-1") -> dict[str, Any]:
    return {
        "task_id": task_id,
        "testing_summary": "Static analysis of the generated Todo model against acceptance criteria.",
        "acceptance_criteria_coverage": {
            "Todo table created in SQLite": True,
            "Todo model has id, title, done fields": True,
        },
        "test_cases": [
            {
                "test_name": "test_todo_table_exists",
                "description": "Verify the todos table is created when the engine initialises.",
                "acceptance_criterion": "Todo table created in SQLite",
                "test_type": "integration",
                "expected_result": "Table 'todos' present in SQLite schema.",
                "test_steps": [
                    "Create in-memory SQLite engine.",
                    "Call Base.metadata.create_all(engine).",
                    "Inspect tables and assert 'todos' is present.",
                ],
                "required_fixtures": ["sqlite_engine"],
            },
            {
                "test_name": "test_todo_model_fields",
                "description": "Verify Todo ORM model exposes id, title, and done attributes.",
                "acceptance_criterion": "Todo model has id, title, done fields",
                "test_type": "unit",
                "expected_result": "Todo instance has id, title, done attributes with correct types.",
                "test_steps": [
                    "Instantiate Todo(title='Buy milk', done=False).",
                    "Assert hasattr(todo, 'id').",
                    "Assert hasattr(todo, 'title').",
                    "Assert hasattr(todo, 'done').",
                ],
                "required_fixtures": [],
            },
        ],
        "results": [
            {
                "test_name": "test_todo_table_exists",
                "status": "proposed",
                "severity": "critical",
                "finding": "Table creation is implied by the ORM model; requires integration test to verify.",
                "evidence": "Class Todo defines __tablename__ = 'todos'.",
                "is_verified": True,
                "recommendation": "Run integration test with in-memory SQLite engine.",
            },
            {
                "test_name": "test_todo_model_fields",
                "status": "verified",
                "severity": "high",
                "finding": "All three required fields (id, title, done) are defined in the model.",
                "evidence": "id = Column(Integer, ...), title = Column(String, ...), done = Column(Boolean, ...).",
                "is_verified": True,
                "recommendation": "No action needed.",
            },
        ],
        "missing_coverage": [],
        "suspected_defects": [],
        "potential_regressions": [],
        "overall_assessment": "pass",
        "testing_notes": "Implementation looks correct. All acceptance criteria plausibly covered.",
    }


# ---------------------------------------------------------------------------
# Schema tests
# ---------------------------------------------------------------------------


class TestTestingOutputSchema:
    def test_valid_schema_passes(self) -> None:
        output = TestingOutput.model_validate(_valid_testing_payload())
        assert output.task_id == "TASK-1"
        assert len(output.test_cases) == 2
        assert output.overall_assessment == "pass"

    def test_duplicate_test_names_rejected(self) -> None:
        payload = _valid_testing_payload()
        # Add a duplicate test name
        payload["test_cases"].append({
            "test_name": "test_todo_table_exists",  # duplicate
            "description": "Another test.",
            "acceptance_criterion": "Todo table created in SQLite",
            "test_type": "unit",
            "expected_result": "Some result.",
            "test_steps": ["Step 1"],
        })
        with pytest.raises(ValidationError, match="Duplicate test_name"):
            TestingOutput.model_validate(payload)

    def test_invalid_test_status_rejected(self) -> None:
        with pytest.raises(ValidationError):
            TestResult(
                test_name="test_something",
                status="executed",  # not a valid Literal
                severity="high",
                finding="Ran the test.",
            )

    def test_invalid_overall_assessment_rejected(self) -> None:
        payload = _valid_testing_payload()
        payload["overall_assessment"] = "unknown"
        with pytest.raises(ValidationError):
            TestingOutput.model_validate(payload)

    def test_invalid_test_type_rejected(self) -> None:
        with pytest.raises(ValidationError):
            TestCase(
                test_name="bad_type_test",
                description="Some description.",
                acceptance_criterion="Some criterion.",
                test_type="e2e",  # not a valid Literal
                expected_result="Something.",
                test_steps=["Step 1"],
            )

    def test_missing_test_cases_rejected(self) -> None:
        """test_cases is required to have at least one item."""
        payload = _valid_testing_payload()
        payload["test_cases"] = []
        with pytest.raises(ValidationError):
            TestingOutput.model_validate(payload)

    def test_all_valid_test_statuses_accepted(self) -> None:
        for status in ("proposed", "verified", "suspected_failure", "missing_coverage", "blocked"):
            result = TestResult(
                test_name=f"test_{status}",
                status=status,
                severity="info",
                finding=f"Finding for {status}.",
            )
            assert result.status == status

    def test_all_valid_overall_assessments_accepted(self) -> None:
        for assessment in ("pass", "fail", "needs_review"):
            payload = _valid_testing_payload()
            payload["overall_assessment"] = assessment
            output = TestingOutput.model_validate(payload)
            assert output.overall_assessment == assessment

    def test_acceptance_criteria_coverage_defaults_empty(self) -> None:
        payload = _valid_testing_payload()
        del payload["acceptance_criteria_coverage"]
        output = TestingOutput.model_validate(payload)
        assert output.acceptance_criteria_coverage == {}

    def test_is_verified_defaults_false(self) -> None:
        result = TestResult(
            test_name="test_default_verified",
            status="proposed",
            finding="A finding.",
        )
        assert result.is_verified is False


# ---------------------------------------------------------------------------
# TesterAgent execution tests
# ---------------------------------------------------------------------------


class TestTesterAgent:
    async def test_valid_testing_report_single_task(self) -> None:
        payload = _valid_testing_payload("TASK-1")
        adapter = MockAdapter(
            responses=[
                RawProviderResponse(
                    content=json.dumps(payload),
                    usage=UsageInfo(prompt_tokens=400, completion_tokens=600, total_tokens=1000),
                    finish_reason="stop",
                    model="groq/llama-3.3-70b-versatile",
                )
            ]
        )
        agent = TesterAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(task_id="TASK-1"))

        assert result.success is True
        assert result.agent_name == AgentName.TESTER
        assert result.error is None
        assert result.output["task_id"] == "TASK-1"
        assert len(result.output["test_cases"]) == 2
        assert result.output["overall_assessment"] == "pass"
        assert result.usage.total_tokens == 1000
        assert result.metadata.provider == "groq"

    async def test_task_id_preserved_in_output(self) -> None:
        """TesterAgent must carry through the exact task_id from the input task."""
        payload = _valid_testing_payload("TASK-2")
        # Update criteria to match TASK-2
        payload["acceptance_criteria_coverage"] = {
            "GET /todos returns 200": True,
            "POST /todos creates a record": False,
        }
        adapter = MockAdapter(
            responses=[RawProviderResponse(content=json.dumps(payload), model="groq/llama-3.3-70b-versatile")]
        )
        agent = TesterAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(task_id="TASK-2", with_developer_output=True))

        assert result.success is True
        assert result.output["task_id"] == "TASK-2"

    async def test_task_id_mismatch_rejected(self) -> None:
        """TesterAgent rejects output with a task_id that doesn't match the assigned task."""
        payload = _valid_testing_payload("TASK-99")  # wrong task_id
        adapter = MockAdapter(
            responses=[RawProviderResponse(content=json.dumps(payload), model="groq/llama-3.3-70b-versatile")]
        )
        agent = TesterAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(task_id="TASK-1"))

        assert result.success is False
        assert result.error is not None
        assert "TASK-99" in result.error
        assert "TASK-1" in result.error

    async def test_missing_acceptance_criteria_coverage_captured(self) -> None:
        """Missing coverage should be reported in missing_coverage list."""
        payload = _valid_testing_payload("TASK-1")
        payload["missing_coverage"] = ["Todo model has id, title, done fields"]
        payload["acceptance_criteria_coverage"]["Todo model has id, title, done fields"] = False
        payload["overall_assessment"] = "needs_review"
        adapter = MockAdapter(
            responses=[RawProviderResponse(content=json.dumps(payload), model="groq/llama-3.3-70b-versatile")]
        )
        agent = TesterAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(task_id="TASK-1"))

        assert result.success is True
        assert len(result.output["missing_coverage"]) == 1
        assert result.output["overall_assessment"] == "needs_review"

    async def test_includes_generated_code_in_prompt(self) -> None:
        """Generated file content must be included in the prompt for static analysis."""
        payload = _valid_testing_payload("TASK-1")
        adapter = MockAdapter(
            responses=[RawProviderResponse(content=json.dumps(payload), model="groq/llama-3.3-70b-versatile")]
        )
        agent = TesterAgent(gateway=_make_gateway(adapter))
        await agent.execute(_make_context(task_id="TASK-1", with_developer_output=True))

        user_msg = adapter.calls[0]["messages"][-1].content
        # Task info must be in prompt
        assert "TASK-1" in user_msg
        assert "Todo table created in SQLite" in user_msg
        # Generated file content must be included
        assert "backend/models.py" in user_msg
        assert "implementation_available" in user_msg

    async def test_no_developer_output_still_produces_report(self) -> None:
        """TesterAgent must succeed even without DeveloperOutput — producing proposed tests only."""
        payload = _valid_testing_payload("TASK-1")
        payload["overall_assessment"] = "needs_review"
        adapter = MockAdapter(
            responses=[RawProviderResponse(content=json.dumps(payload), model="groq/llama-3.3-70b-versatile")]
        )
        agent = TesterAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(task_id="TASK-1", with_developer_output=False))

        assert result.success is True
        # Prompt should note that implementation is unavailable
        user_msg = adapter.calls[0]["messages"][-1].content
        assert "implementation_available" in user_msg

    async def test_dependency_outputs_included_in_prompt(self) -> None:
        """When TASK-2 depends on TASK-1, TASK-1 developer output summary should be in prompt."""
        payload = _valid_testing_payload("TASK-2")
        payload["acceptance_criteria_coverage"] = {
            "GET /todos returns 200": True,
            "POST /todos creates a record": False,
        }
        adapter = MockAdapter(
            responses=[RawProviderResponse(content=json.dumps(payload), model="groq/llama-3.3-70b-versatile")]
        )
        agent = TesterAgent(gateway=_make_gateway(adapter))
        ctx = _make_context(task_id="TASK-2", with_developer_output=True)
        # Also inject TASK-1 developer output for regression analysis
        ctx.previous_agent_outputs["developer_TASK-1"] = _sample_developer_output("TASK-1")
        result = await agent.execute(ctx)

        assert result.success is True
        user_msg = adapter.calls[0]["messages"][-1].content
        # Dependency output summary should appear in prompt
        assert "TASK-1" in user_msg

    async def test_suspected_defects_preserved_in_output(self) -> None:
        payload = _valid_testing_payload("TASK-1")
        payload["suspected_defects"] = [
            "Title column allows NULL — not enforced at DB level beyond nullable=False.",
            "No index on title column — may cause slow lookups at scale.",
        ]
        payload["overall_assessment"] = "needs_review"
        adapter = MockAdapter(
            responses=[RawProviderResponse(content=json.dumps(payload), model="groq/llama-3.3-70b-versatile")]
        )
        agent = TesterAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(task_id="TASK-1"))

        assert result.success is True
        assert len(result.output["suspected_defects"]) == 2

    async def test_missing_plan_fails_before_gateway(self) -> None:
        adapter = MockAdapter(responses=[])
        agent = TesterAgent(gateway=_make_gateway(adapter))
        ctx = _make_context(task_id="TASK-1")
        ctx.implementation_plan = None
        ctx.previous_agent_outputs = {}
        result = await agent.execute(ctx)

        assert result.success is False
        assert "PlannerOutput" in result.error
        assert len(adapter.calls) == 0

    async def test_missing_task_id_constraint_fails_before_gateway(self) -> None:
        adapter = MockAdapter(responses=[])
        agent = TesterAgent(gateway=_make_gateway(adapter))
        ctx = _make_context(task_id="TASK-1")
        ctx.constraints = {}  # no current_task_id
        result = await agent.execute(ctx)

        assert result.success is False
        assert "current_task_id" in result.error
        assert len(adapter.calls) == 0

    async def test_unknown_task_id_fails_before_gateway(self) -> None:
        adapter = MockAdapter(responses=[])
        agent = TesterAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(task_id="TASK-999"))

        assert result.success is False
        assert "TASK-999" in result.error
        assert len(adapter.calls) == 0

    async def test_malformed_model_response_exhausts_retries(self) -> None:
        adapter = MockAdapter(
            responses=[
                RawProviderResponse(content="not json"),
                RawProviderResponse(content='{"task_id": "TASK-1"}'),  # missing required fields
            ]
        )
        agent = TesterAgent(gateway=_make_gateway(adapter, max_retries=2))
        result = await agent.execute(_make_context(task_id="TASK-1"))

        assert result.success is False
        assert "validation failed" in result.error.lower()
        assert len(adapter.calls) == 2

    async def test_gateway_errors_return_structured_failure(self) -> None:
        for exc in (
            LLMTimeoutError("timed out", provider="groq"),
            LLMAuthenticationError("bad key", provider="groq"),
            ProviderUnavailableError("unavailable", provider="groq"),
        ):
            adapter = MockAdapter(responses=[exc, exc])
            agent = TesterAgent(gateway=_make_gateway(adapter, max_retries=2))
            result = await agent.execute(_make_context(task_id="TASK-1"))

            assert result.success is False
            assert result.output == {}
            assert result.error is not None
            assert result.metadata.provider == "groq"

    async def test_overall_assessment_fail_captured(self) -> None:
        """When the LLM returns overall_assessment='fail', the report must reflect it."""
        payload = _valid_testing_payload("TASK-1")
        payload["overall_assessment"] = "fail"
        payload["suspected_defects"] = ["Critical: id column type mismatch."]
        payload["results"][0]["status"] = "suspected_failure"
        payload["results"][0]["severity"] = "critical"
        adapter = MockAdapter(
            responses=[RawProviderResponse(content=json.dumps(payload), model="groq/llama-3.3-70b-versatile")]
        )
        agent = TesterAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(task_id="TASK-1"))

        assert result.success is True  # agent itself succeeded — the content says fail
        assert result.output["overall_assessment"] == "fail"
        assert len(result.output["suspected_defects"]) == 1
