"""Mocked unit tests for BaseAgent and PlannerAgent."""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import pytest
from pydantic import BaseModel, ValidationError

from backend.agents.context import AgentContext
from backend.agents.planner import PlannerAgent
from backend.agents.schemas import PlannedTask, PlannerOutput, RequirementsSummary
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


class MockAdapter(ProviderAdapter):
    """In-memory mock ProviderAdapter — never hits real LLM APIs."""

    def __init__(
        self,
        provider_name: str = "gemini",
        responses: list[Any] | None = None,
    ) -> None:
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
            {
                "messages": messages,
                "model": model,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "timeout": timeout,
                "response_format": response_format,
            }
        )
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _make_context(
    requirement: str = "Build a REST API for a todo app with FastAPI and SQLite.",
    constraints: dict[str, Any] | None = None,
) -> AgentContext:
    return AgentContext(
        task_id=uuid4(),
        project_id=uuid4(),
        workspace_id="ws-test-1",
        agent_run_id=uuid4(),
        user_requirement=requirement,
        current_state=TaskStatus.PLANNING,
        constraints=constraints or {},
    )


def _make_gateway(adapter: MockAdapter, max_retries: int = 2) -> LLMGateway:
    return LLMGateway(
        router=ModelRouter(adapters={adapter.provider_name: adapter}),
        max_retries=max_retries,
    )


# ---------------------------------------------------------------------------
# PlannerOutput schema & dependency validation
# ---------------------------------------------------------------------------


class TestPlannerOutputSchema:
    def test_valid_schema_and_topological_ordering(self) -> None:
        # Provide TASK-2 before TASK-1 even though TASK-2 depends on TASK-1
        plan = PlannerOutput(
            project_summary="Todo API",
            requirements=RequirementsSummary(
                functional=["Create todo", "List todos"],
                technical=["FastAPI", "SQLite"],
            ),
            architecture_overview="Modular FastAPI app with SQLAlchemy models.",
            tasks=[
                PlannedTask(
                    task_id="TASK-2",
                    task_title="Implement routes",
                    description="Add CRUD routes",
                    dependencies=["TASK-1"],
                    expected_files=["app/routes.py"],
                    acceptance_criteria=["GET /todos returns 200"],
                    priority="high",
                    estimated_complexity="medium",
                ),
                PlannedTask(
                    task_id="TASK-1",
                    task_title="Create database models",
                    description="Define Todo model",
                    dependencies=[],
                    expected_files=["app/models.py"],
                    acceptance_criteria=["Table created in SQLite"],
                    priority="critical",
                    estimated_complexity="low",
                ),
            ],
            risks=["No auth specified"],
            unresolved_questions=["Should todos have due dates?"],
        )

        ordered = plan.ordered_tasks()
        assert [t.task_id for t in ordered] == ["TASK-1", "TASK-2"]

    def test_rejects_circular_dependencies(self) -> None:
        with pytest.raises(ValidationError, match="Circular dependency"):
            PlannerOutput(
                project_summary="Broken plan",
                requirements=RequirementsSummary(functional=["F1"], technical=["T1"]),
                architecture_overview="Overview",
                tasks=[
                    PlannedTask(
                        task_id="T1",
                        task_title="Task 1",
                        description="Desc 1",
                        dependencies=["T2"],
                        acceptance_criteria=["Done"],
                    ),
                    PlannedTask(
                        task_id="T2",
                        task_title="Task 2",
                        description="Desc 2",
                        dependencies=["T1"],
                        acceptance_criteria=["Done"],
                    ),
                ],
            )

    def test_rejects_unknown_and_self_dependencies(self) -> None:
        with pytest.raises(ValidationError, match="unknown task_id"):
            PlannerOutput(
                project_summary="Unknown dep",
                requirements=RequirementsSummary(),
                architecture_overview="Overview",
                tasks=[
                    PlannedTask(
                        task_id="T1",
                        task_title="Task 1",
                        description="Desc",
                        dependencies=["T999"],
                        acceptance_criteria=["Done"],
                    )
                ],
            )

        with pytest.raises(ValidationError, match="cannot depend on itself"):
            PlannerOutput(
                project_summary="Self dep",
                requirements=RequirementsSummary(),
                architecture_overview="Overview",
                tasks=[
                    PlannedTask(
                        task_id="T1",
                        task_title="Task 1",
                        description="Desc",
                        dependencies=["T1"],
                        acceptance_criteria=["Done"],
                    )
                ],
            )


# ---------------------------------------------------------------------------
# PlannerAgent & BaseAgent tests
# ---------------------------------------------------------------------------


class TestPlannerAgent:
    async def test_valid_project_request(self) -> None:
        payload = {
            "project_summary": "A lightweight FastAPI todo service.",
            "requirements": {
                "functional": ["Create, list, update, delete todos"],
                "technical": ["Python 3.12", "FastAPI", "pytest"],
            },
            "architecture_overview": "Single-service FastAPI app with in-memory store.",
            "tasks": [
                {
                    "task_id": "TASK-1",
                    "task_title": "Create FastAPI app",
                    "description": "Set up app and models.",
                    "dependencies": [],
                    "expected_files": ["main.py", "models.py"],
                    "acceptance_criteria": ["App starts on port 8000"],
                    "priority": "critical",
                    "estimated_complexity": "low",
                },
                {
                    "task_id": "TASK-2",
                    "task_title": "Add unit tests",
                    "description": "Test CRUD endpoints.",
                    "dependencies": ["TASK-1"],
                    "expected_files": ["test_main.py"],
                    "acceptance_criteria": ["pytest passes"],
                    "priority": "high",
                    "estimated_complexity": "low",
                },
            ],
            "risks": ["In-memory store loses data on restart"],
            "unresolved_questions": [],
        }

        adapter = MockAdapter(
            responses=[
                RawProviderResponse(
                    content=json.dumps(payload),
                    usage=UsageInfo(prompt_tokens=120, completion_tokens=210, total_tokens=330),
                    finish_reason="stop",
                    model="gemini/gemini-2.0-flash",
                )
            ]
        )
        agent = PlannerAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context())

        assert result.success is True
        assert result.agent_name == AgentName.PLANNER
        assert result.error is None
        assert result.output["project_summary"] == "A lightweight FastAPI todo service."
        assert len(result.output["tasks"]) == 2
        assert result.usage.total_tokens == 330
        assert result.metadata.provider == "gemini"
        assert result.metadata.model == "gemini/gemini-2.0-flash"
        assert result.metadata.completed_at is not None

    async def test_vague_project_request_captures_questions_and_risks(self) -> None:
        payload = {
            "project_summary": "A social media platform (scope underspecified).",
            "requirements": {
                "functional": ["User profiles", "Posts feed"],
                "technical": ["Web backend", "Database"],
            },
            "architecture_overview": "Standard web API + database.",
            "tasks": [
                {
                    "task_id": "TASK-1",
                    "task_title": "Define core data models",
                    "description": "Create User and Post models.",
                    "dependencies": [],
                    "expected_files": ["models.py"],
                    "acceptance_criteria": ["Models validate cleanly"],
                    "priority": "high",
                    "estimated_complexity": "medium",
                }
            ],
            "risks": ["Scope ambiguity may cause rework"],
            "unresolved_questions": [
                "Should authentication be required?",
                "Are real-time notifications needed?",
            ],
        }
        adapter = MockAdapter(
            responses=[RawProviderResponse(content=json.dumps(payload), model="gemini/gemini-2.0-flash")]
        )
        agent = PlannerAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(requirement="Build a social app"))

        assert result.success is True
        assert len(result.output["unresolved_questions"]) == 2
        assert len(result.output["risks"]) >= 1

    async def test_complex_multi_module_project_and_dependency_reordering(self) -> None:
        # Intentionally out-of-order tasks to verify topological sorting in post_process
        payload = {
            "project_summary": "E-commerce platform with auth, catalog, cart, and checkout.",
            "requirements": {
                "functional": ["Auth", "Product catalog", "Cart", "Checkout"],
                "technical": ["FastAPI", "PostgreSQL", "JWT", "Stripe mock"],
            },
            "architecture_overview": "Modular backend split into auth, catalog, cart, orders.",
            "tasks": [
                {
                    "task_id": "T3",
                    "task_title": "Checkout service",
                    "description": "Process orders from cart.",
                    "dependencies": ["T1", "T2"],
                    "expected_files": ["orders/service.py", "orders/routes.py"],
                    "acceptance_criteria": ["Order persisted and cart cleared"],
                    "priority": "critical",
                    "estimated_complexity": "high",
                },
                {
                    "task_id": "T2",
                    "task_title": "Product catalog",
                    "description": "Manage products and inventory.",
                    "dependencies": ["T1"],
                    "expected_files": ["catalog/models.py", "catalog/routes.py"],
                    "acceptance_criteria": ["Products listed and filtered"],
                    "priority": "high",
                    "estimated_complexity": "medium",
                },
                {
                    "task_id": "T1",
                    "task_title": "Auth & DB foundation",
                    "description": "Set up database and JWT auth.",
                    "dependencies": [],
                    "expected_files": ["core/db.py", "auth/jwt.py"],
                    "acceptance_criteria": ["Users can register and login"],
                    "priority": "critical",
                    "estimated_complexity": "medium",
                },
            ],
            "risks": ["Concurrency during inventory decrement"],
            "unresolved_questions": ["Payment gateway provider?"],
        }
        adapter = MockAdapter(
            responses=[RawProviderResponse(content=json.dumps(payload), model="gemini/gemini-2.0-flash")]
        )
        agent = PlannerAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(
            _make_context(
                requirement="Build a multi-module e-commerce backend with auth, catalog, and checkout.",
                constraints={"model_preference": "gemini/gemini-2.0-flash", "temperature": 0.1},
            )
        )

        assert result.success is True
        ordered_ids = [t["task_id"] for t in result.output["tasks"]]
        assert ordered_ids == ["T1", "T2", "T3"]
        assert adapter.calls[0]["temperature"] == 0.1

    async def test_invalid_model_response_exhausts_retries_and_returns_failure(self) -> None:
        adapter = MockAdapter(
            responses=[
                RawProviderResponse(content="not json at all"),
                RawProviderResponse(content='{"project_summary": "missing fields"}'),
            ]
        )
        agent = PlannerAgent(gateway=_make_gateway(adapter, max_retries=2))
        result = await agent.execute(_make_context())

        assert result.success is False
        assert result.error is not None
        assert "validation failed" in result.error.lower()
        assert len(adapter.calls) == 2

    async def test_gateway_errors_return_structured_agent_failure(self) -> None:
        for exc in (
            LLMTimeoutError("timed out", provider="gemini"),
            LLMAuthenticationError("invalid key", provider="gemini"),
            ProviderUnavailableError("down", provider="gemini"),
        ):
            adapter = MockAdapter(responses=[exc, exc])
            agent = PlannerAgent(gateway=_make_gateway(adapter, max_retries=2))
            result = await agent.execute(_make_context())

            assert result.success is False
            assert result.output == {}
            assert result.error is not None
            assert result.metadata.provider == "gemini"

    async def test_empty_user_request_fails_without_calling_gateway(self) -> None:
        adapter = MockAdapter(responses=[])
        agent = PlannerAgent(gateway=_make_gateway(adapter))

        for empty_req in ("", "   \n\t  "):
            result = await agent.execute(_make_context(requirement=empty_req))
            assert result.success is False
            assert result.error == "User requirement must not be empty"
            assert len(adapter.calls) == 0
