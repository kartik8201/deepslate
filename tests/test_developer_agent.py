"""Mocked unit tests for DeveloperAgent, DeveloperOutput, GeneratedFile, and ImplementationChange."""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import pytest
from pydantic import BaseModel, ValidationError

from backend.agents.context import AgentContext
from backend.agents.developer import DeveloperAgent
from backend.agents.schemas import (
    ArchitectureOutput,
    ArchitectureOverview,
    ComponentDefinition,
    DataFlowDefinition,
    DirectoryStructure,
    DeveloperOutput,
    GeneratedFile,
    ImplementationChange,
    InterfaceDefinition,
    ModuleDefinition,
    PlannedTask,
    PlannerOutput,
    RequirementsSummary,
    TechnologyDecision,
)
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
                acceptance_criteria=["Todo table created"],
                priority="critical",
                estimated_complexity="low",
            ),
            PlannedTask(
                task_id="TASK-2",
                task_title="REST routes",
                description="Implement CRUD endpoints.",
                dependencies=["TASK-1"],
                expected_files=["backend/routes.py"],
                acceptance_criteria=["GET /todos returns 200"],
                priority="high",
                estimated_complexity="medium",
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
            ComponentDefinition(
                component_id="comp-api",
                name="API",
                layer="backend",
                responsibility="Serve CRUD endpoints.",
                dependencies=["comp-db"],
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
            ModuleDefinition(
                module_name="api_routes",
                component_id="comp-api",
                responsibility="CRUD routes.",
                files=["backend/routes.py"],
                mapped_task_ids=["TASK-2"],
            ),
        ],
        interfaces=[
            InterfaceDefinition(
                interface_name="Todo REST",
                interface_type="rest",
                producer="comp-api",
                consumer="comp-api",
                endpoint_or_signature="GET /todos",
                request_schema="None",
                response_schema="list[TodoResponse]",
                description="List all todos.",
            )
        ],
        data_flows=[
            DataFlowDefinition(
                flow_name="Create todo",
                source="comp-api",
                destination="comp-db",
                protocol_or_mechanism="SQLAlchemy",
                steps=["Validate input", "Persist to SQLite"],
            )
        ],
        technology_decisions=[
            TechnologyDecision(
                category="backend_framework",
                choice="FastAPI",
                rationale="Async native.",
                is_confirmed_requirement=True,
                dependencies=["fastapi", "uvicorn"],
            ),
            TechnologyDecision(
                category="orm",
                choice="SQLAlchemy 2.0",
                rationale="Async ORM.",
                is_confirmed_requirement=False,
                dependencies=["sqlalchemy", "aiosqlite"],
            ),
        ],
        directory_structure=DirectoryStructure(
            root_name="todo-app",
            directories=["backend", "tests"],
            key_files=["backend/models.py", "backend/routes.py"],
            tree_summary="todo-app/\n  backend/\n  tests/",
        ),
        task_mappings={
            "TASK-1": ["comp-db"],
            "TASK-2": ["comp-api"],
        },
        risks=[],
        unresolved_decisions=[],
    )


def _make_context(
    task_id: str = "TASK-1",
    plan: PlannerOutput | None = None,
    arch: ArchitectureOutput | None = None,
    extra_constraints: dict[str, Any] | None = None,
) -> AgentContext:
    p = plan or _sample_plan()
    a = arch or _sample_arch()
    constraints: dict[str, Any] = {"current_task_id": task_id}
    if extra_constraints:
        constraints.update(extra_constraints)
    return AgentContext(
        task_id=uuid4(),
        project_id=uuid4(),
        workspace_id="ws-dev-1",
        agent_run_id=uuid4(),
        user_requirement="Build a FastAPI todo service with SQLite and pytest.",
        current_state=TaskStatus.DEVELOPING,
        implementation_plan=p.model_dump(mode="json"),
        architecture=a.model_dump(mode="json"),
        constraints=constraints,
    )


def _make_gateway(adapter: MockAdapter, max_retries: int = 2) -> LLMGateway:
    return LLMGateway(
        router=ModelRouter(adapters={adapter.provider_name: adapter}),
        max_retries=max_retries,
    )


def _valid_developer_payload(task_id: str = "TASK-1") -> dict[str, Any]:
    return {
        "task_id": task_id,
        "implementation_summary": "Implemented SQLAlchemy Todo model with async session.",
        "generated_files": [
            {
                "path": "backend/models.py",
                "content": "from sqlalchemy import Column, Integer, String\nclass Todo:\n    id = Column(Integer, primary_key=True)\n    title = Column(String)",
                "language": "python",
                "purpose": "SQLAlchemy ORM model for Todo entity.",
            }
        ],
        "changes": [],
        "dependencies_required": [],
        "unresolved_issues": [],
        "implementation_notes": "Used declarative base; async session configured elsewhere.",
    }


# ---------------------------------------------------------------------------
# Schema validation tests
# ---------------------------------------------------------------------------


class TestDeveloperOutputSchema:
    def test_valid_schema_passes(self) -> None:
        output = DeveloperOutput.model_validate(_valid_developer_payload())
        assert output.task_id == "TASK-1"
        assert len(output.generated_files) == 1

    def test_duplicate_file_paths_rejected(self) -> None:
        bad = _valid_developer_payload()
        bad["generated_files"].append({
            "path": "backend/models.py",
            "content": "# duplicate",
            "language": "python",
            "purpose": "Duplicate file.",
        })
        with pytest.raises(ValidationError, match="Duplicate generated file path"):
            DeveloperOutput.model_validate(bad)

    def test_absolute_path_rejected(self) -> None:
        with pytest.raises(ValidationError, match="relative path"):
            GeneratedFile(
                path="/etc/passwd",
                content="# nope",
                language="text",
                purpose="Malicious.",
            )

    def test_parent_traversal_rejected(self) -> None:
        for bad_path in ("../secret.py", "../../etc/hosts", "a/../../secret"):
            with pytest.raises(ValidationError, match="parent directories"):
                GeneratedFile(
                    path=bad_path,
                    content="# nope",
                    language="python",
                    purpose="Traversal attempt.",
                )

    def test_empty_path_rejected(self) -> None:
        with pytest.raises(ValidationError):
            GeneratedFile(path="", content="x", language="python", purpose="Empty path.")

    def test_multiple_files_different_paths(self) -> None:
        payload = _valid_developer_payload()
        payload["generated_files"].append({
            "path": "backend/db.py",
            "content": "# db setup",
            "language": "python",
            "purpose": "Database session setup.",
        })
        output = DeveloperOutput.model_validate(payload)
        assert len(output.generated_files) == 2

    def test_implementation_change_validates_path(self) -> None:
        with pytest.raises(ValidationError, match="relative path"):
            ImplementationChange(
                file_path="/absolute/path.py",
                change_type="modify",
                explanation="Bad path.",
            )

    def test_valid_implementation_change(self) -> None:
        change = ImplementationChange(
            file_path="backend/routes.py",
            change_type="modify",
            explanation="Add new endpoint.",
        )
        assert change.file_path == "backend/routes.py"


# ---------------------------------------------------------------------------
# DeveloperAgent execution tests
# ---------------------------------------------------------------------------


class TestDeveloperAgent:
    async def test_valid_code_generation_single_file(self) -> None:
        payload = _valid_developer_payload("TASK-1")
        adapter = MockAdapter(
            responses=[
                RawProviderResponse(
                    content=json.dumps(payload),
                    usage=UsageInfo(prompt_tokens=300, completion_tokens=500, total_tokens=800),
                    finish_reason="stop",
                    model="groq/llama-3.3-70b-versatile",
                )
            ]
        )
        agent = DeveloperAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(task_id="TASK-1"))

        assert result.success is True
        assert result.agent_name == AgentName.DEVELOPER
        assert result.error is None
        assert result.output["task_id"] == "TASK-1"
        assert len(result.output["generated_files"]) == 1
        assert result.output["generated_files"][0]["path"] == "backend/models.py"
        assert result.usage.total_tokens == 800
        assert result.metadata.provider == "groq"
        assert result.metadata.completed_at is not None

    async def test_multiple_generated_files(self) -> None:
        payload = _valid_developer_payload("TASK-2")
        payload["generated_files"] = [
            {
                "path": "backend/routes.py",
                "content": "from fastapi import APIRouter\nrouter = APIRouter()",
                "language": "python",
                "purpose": "CRUD route handlers.",
            },
            {
                "path": "backend/schemas.py",
                "content": "from pydantic import BaseModel\nclass TodoCreate(BaseModel):\n    title: str",
                "language": "python",
                "purpose": "Pydantic request/response schemas.",
            },
        ]
        adapter = MockAdapter(
            responses=[RawProviderResponse(content=json.dumps(payload), model="groq/llama-3.3-70b-versatile")]
        )
        agent = DeveloperAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(task_id="TASK-2"))

        assert result.success is True
        assert len(result.output["generated_files"]) == 2
        paths = [f["path"] for f in result.output["generated_files"]]
        assert "backend/routes.py" in paths
        assert "backend/schemas.py" in paths

    async def test_task_id_mismatch_rejected(self) -> None:
        # Agent asked to implement TASK-1 but output claims TASK-99
        payload = _valid_developer_payload("TASK-99")
        adapter = MockAdapter(
            responses=[RawProviderResponse(content=json.dumps(payload), model="groq/llama-3.3-70b-versatile")]
        )
        agent = DeveloperAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(task_id="TASK-1"))

        assert result.success is False
        assert result.error is not None
        assert "TASK-99" in result.error
        assert "TASK-1" in result.error

    async def test_includes_task_context_in_prompt(self) -> None:
        payload = _valid_developer_payload("TASK-1")
        adapter = MockAdapter(
            responses=[RawProviderResponse(content=json.dumps(payload), model="groq/llama-3.3-70b-versatile")]
        )
        agent = DeveloperAgent(gateway=_make_gateway(adapter))
        await agent.execute(_make_context(task_id="TASK-1"))

        user_msg = adapter.calls[0]["messages"][-1].content
        assert "TASK-1" in user_msg
        assert "Database models" in user_msg
        assert "backend/models.py" in user_msg

    async def test_dependency_output_included_in_prompt(self) -> None:
        """When TASK-2 depends on TASK-1, TASK-1's developer output should appear in prompt."""
        payload = _valid_developer_payload("TASK-2")
        payload["generated_files"] = [
            {
                "path": "backend/routes.py",
                "content": "# routes",
                "language": "python",
                "purpose": "CRUD routes.",
            }
        ]
        adapter = MockAdapter(
            responses=[RawProviderResponse(content=json.dumps(payload), model="groq/llama-3.3-70b-versatile")]
        )
        agent = DeveloperAgent(gateway=_make_gateway(adapter))
        ctx = _make_context(task_id="TASK-2")
        ctx.previous_agent_outputs["developer_TASK-1"] = {
            "implementation_summary": "Created Todo model.",
            "generated_files": [{"path": "backend/models.py"}],
        }
        result = await agent.execute(ctx)

        assert result.success is True
        user_msg = adapter.calls[0]["messages"][-1].content
        assert "developer_TASK-1" in user_msg or "TASK-1" in user_msg

    async def test_missing_plan_fails_before_gateway(self) -> None:
        adapter = MockAdapter(responses=[])
        agent = DeveloperAgent(gateway=_make_gateway(adapter))
        ctx = _make_context(task_id="TASK-1")
        ctx.implementation_plan = None
        ctx.previous_agent_outputs = {}
        result = await agent.execute(ctx)

        assert result.success is False
        assert "PlannerOutput" in result.error
        assert len(adapter.calls) == 0

    async def test_missing_architecture_fails_before_gateway(self) -> None:
        adapter = MockAdapter(responses=[])
        agent = DeveloperAgent(gateway=_make_gateway(adapter))
        ctx = _make_context(task_id="TASK-1")
        ctx.architecture = None
        ctx.previous_agent_outputs = {}
        result = await agent.execute(ctx)

        assert result.success is False
        assert "ArchitectureOutput" in result.error
        assert len(adapter.calls) == 0

    async def test_missing_task_id_constraint_fails_before_gateway(self) -> None:
        adapter = MockAdapter(responses=[])
        agent = DeveloperAgent(gateway=_make_gateway(adapter))
        ctx = _make_context(task_id="TASK-1")
        ctx.constraints = {}  # Remove current_task_id
        result = await agent.execute(ctx)

        assert result.success is False
        assert "current_task_id" in result.error
        assert len(adapter.calls) == 0

    async def test_unknown_task_id_fails_before_gateway(self) -> None:
        adapter = MockAdapter(responses=[])
        agent = DeveloperAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(task_id="TASK-999"))

        assert result.success is False
        assert "TASK-999" in result.error
        assert len(adapter.calls) == 0

    async def test_malformed_model_response_exhausts_retries(self) -> None:
        adapter = MockAdapter(
            responses=[
                RawProviderResponse(content="not json at all"),
                RawProviderResponse(content='{"task_id": "TASK-1"}'),  # Missing required fields
            ]
        )
        agent = DeveloperAgent(gateway=_make_gateway(adapter, max_retries=2))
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
            agent = DeveloperAgent(gateway=_make_gateway(adapter, max_retries=2))
            result = await agent.execute(_make_context(task_id="TASK-1"))

            assert result.success is False
            assert result.output == {}
            assert result.error is not None
            assert result.metadata.provider == "groq"

    async def test_unresolved_issues_preserved_in_output(self) -> None:
        payload = _valid_developer_payload("TASK-1")
        payload["unresolved_issues"] = [
            "Unclear whether to use sync or async SQLAlchemy session factory.",
            "No auth middleware specified for protected routes.",
        ]
        adapter = MockAdapter(
            responses=[RawProviderResponse(content=json.dumps(payload), model="groq/llama-3.3-70b-versatile")]
        )
        agent = DeveloperAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(task_id="TASK-1"))

        assert result.success is True
        assert len(result.output["unresolved_issues"]) == 2
