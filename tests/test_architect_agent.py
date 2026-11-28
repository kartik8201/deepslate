"""Mocked unit tests for ArchitectAgent and ArchitectureOutput schemas."""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import pytest
from pydantic import BaseModel, ValidationError

from backend.agents.architect import ArchitectAgent
from backend.agents.context import AgentContext
from backend.agents.schemas import (
    ArchitectureOutput,
    ArchitectureOverview,
    ArchitectureRisk,
    ComponentDefinition,
    DataFlowDefinition,
    DirectoryStructure,
    InterfaceDefinition,
    ModuleDefinition,
    PlannedTask,
    PlannerOutput,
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


def _sample_plan() -> PlannerOutput:
    return PlannerOutput(
        project_summary="Task tracker web application with FastAPI and React.",
        requirements=RequirementsSummary(
            functional=["Create and list tasks", "Real-time status updates"],
            technical=["FastAPI backend", "SQLite database", "React frontend"],
        ),
        architecture_overview="Client-server architecture with REST and WebSockets.",
        tasks=[
            PlannedTask(
                task_id="TASK-1",
                task_title="Database & models",
                description="Set up SQLite models.",
                dependencies=[],
                expected_files=["backend/models.py"],
                acceptance_criteria=["Schema created"],
                priority="critical",
                estimated_complexity="low",
            ),
            PlannedTask(
                task_id="TASK-2",
                task_title="Backend REST & WS API",
                description="Implement endpoints and WebSocket stream.",
                dependencies=["TASK-1"],
                expected_files=["backend/routes.py", "backend/ws.py"],
                acceptance_criteria=["Endpoints return 200"],
                priority="high",
                estimated_complexity="medium",
            ),
            PlannedTask(
                task_id="TASK-3",
                task_title="React dashboard",
                description="Build task UI.",
                dependencies=["TASK-2"],
                expected_files=["frontend/src/App.tsx"],
                acceptance_criteria=["Dashboard renders tasks"],
                priority="high",
                estimated_complexity="medium",
            ),
        ],
        risks=["WebSocket reconnection handling"],
        unresolved_questions=["Should auth be included in MVP?"],
    )


def _valid_architecture_payload() -> dict[str, Any]:
    return {
        "overview": {
            "summary": "Modular client-server architecture with FastAPI, SQLite, and React.",
            "architectural_style": "Modular Monolith + SPA Frontend",
            "confirmed_requirements": [
                "FastAPI backend",
                "SQLite database",
                "React frontend",
            ],
            "architectural_recommendations": [
                "Use SQLAlchemy 2.0 async ORM",
                "Use WebSocket event envelope with sequence numbers",
            ],
            "security_considerations": [
                "Validate all input with Pydantic schemas",
                "Restrict CORS origins to frontend host",
            ],
            "scalability_considerations": [
                "SQLite WAL mode for concurrent reads",
            ],
        },
        "components": [
            {
                "component_id": "comp-db",
                "name": "SQLite Persistence",
                "layer": "database",
                "responsibility": "Store tasks and events.",
                "dependencies": [],
            },
            {
                "component_id": "comp-api",
                "name": "FastAPI Backend",
                "layer": "backend",
                "responsibility": "Serve REST API and WebSocket updates.",
                "dependencies": ["comp-db"],
            },
            {
                "component_id": "comp-ui",
                "name": "React Dashboard",
                "layer": "frontend",
                "responsibility": "Render task list and live status.",
                "dependencies": ["comp-api"],
            },
            {
                "component_id": "comp-infra",
                "name": "Docker & Config",
                "layer": "infrastructure",
                "responsibility": "Containerize and configure runtime.",
                "dependencies": [],
            },
        ],
        "modules": [
            {
                "module_name": "database",
                "component_id": "comp-db",
                "responsibility": "ORM models and session setup.",
                "files": ["backend/models.py", "backend/db.py"],
                "mapped_task_ids": ["TASK-1"],
            },
            {
                "module_name": "api_routes",
                "component_id": "comp-api",
                "responsibility": "REST endpoints for tasks.",
                "files": ["backend/routes.py"],
                "mapped_task_ids": ["TASK-2"],
            },
            {
                "module_name": "ws_stream",
                "component_id": "comp-api",
                "responsibility": "WebSocket event broadcasting.",
                "files": ["backend/ws.py"],
                "mapped_task_ids": ["TASK-2"],
            },
            {
                "module_name": "dashboard_ui",
                "component_id": "comp-ui",
                "responsibility": "Task creation and live list UI.",
                "files": ["frontend/src/App.tsx"],
                "mapped_task_ids": ["TASK-3"],
            },
        ],
        "interfaces": [
            {
                "interface_name": "Tasks REST API",
                "interface_type": "rest",
                "producer": "comp-api",
                "consumer": "comp-ui",
                "endpoint_or_signature": "GET /api/v1/tasks",
                "request_schema": "None",
                "response_schema": "list[TaskResponse]",
                "description": "List all tasks.",
            },
            {
                "interface_name": "Task Events WebSocket",
                "interface_type": "websocket",
                "producer": "comp-api",
                "consumer": "comp-ui",
                "endpoint_or_signature": "WS /ws/tasks/{task_id}",
                "request_schema": "None",
                "response_schema": "TaskEventEnvelope",
                "description": "Stream real-time task state transitions.",
            },
        ],
        "data_flows": [
            {
                "flow_name": "Task Creation & Broadcast",
                "source": "comp-ui",
                "destination": "comp-db",
                "protocol_or_mechanism": "HTTP POST -> SQLAlchemy",
                "steps": [
                    "Frontend posts task requirement to FastAPI",
                    "Backend persists task to SQLite",
                    "Backend broadcasts event over WebSocket",
                ],
            }
        ],
        "technology_decisions": [
            {
                "category": "backend_framework",
                "choice": "FastAPI",
                "rationale": "Async-native Python API framework with Pydantic validation.",
                "is_confirmed_requirement": True,
                "dependencies": ["fastapi", "uvicorn", "pydantic"],
            },
            {
                "category": "orm",
                "choice": "SQLAlchemy 2.0",
                "rationale": "Recommended ORM for clean async SQLite access.",
                "is_confirmed_requirement": False,
                "dependencies": ["sqlalchemy", "aiosqlite"],
            },
        ],
        "directory_structure": {
            "root_name": "task-tracker",
            "directories": ["backend", "frontend/src", "tests"],
            "key_files": [
                "backend/models.py",
                "backend/routes.py",
                "backend/ws.py",
                "frontend/src/App.tsx",
            ],
            "tree_summary": "task-tracker/\n  backend/\n  frontend/src/\n  tests/",
        },
        "task_mappings": {
            "TASK-1": ["comp-db"],
            "TASK-2": ["comp-api"],
            "TASK-3": ["comp-ui"],
        },
        "risks": [
            {
                "risk_id": "RISK-1",
                "description": "WebSocket disconnects require client replay.",
                "severity": "medium",
                "mitigation": "Persist sequence numbers for catch-up.",
                "is_unresolved_decision": False,
            }
        ],
        "unresolved_decisions": ["Authentication mechanism for MVP"],
    }


def _make_context(
    plan: PlannerOutput | dict[str, Any] | None = None,
    use_previous_outputs: bool = False,
) -> AgentContext:
    plan_dict = plan.model_dump(mode="json") if isinstance(plan, PlannerOutput) else plan
    return AgentContext(
        task_id=uuid4(),
        project_id=uuid4(),
        workspace_id="ws-arch-1",
        agent_run_id=uuid4(),
        user_requirement="Build a task tracker web app with FastAPI, SQLite, and React.",
        current_state=TaskStatus.ARCHITECTING,
        implementation_plan=None if use_previous_outputs else plan_dict,
        previous_agent_outputs={"planner": plan_dict} if (use_previous_outputs and plan_dict) else {},
    )


def _make_gateway(adapter: MockAdapter, max_retries: int = 2) -> LLMGateway:
    return LLMGateway(
        router=ModelRouter(adapters={adapter.provider_name: adapter}),
        max_retries=max_retries,
    )


# ---------------------------------------------------------------------------
# Schema validation tests
# ---------------------------------------------------------------------------


class TestArchitectureOutputSchema:
    def test_valid_architecture_output_model(self) -> None:
        model = ArchitectureOutput.model_validate(_valid_architecture_payload())
        assert len(model.components) == 4
        assert len(model.modules) == 4
        assert len(model.interfaces) == 2
        assert model.directory_structure.root_name == "task-tracker"

    def test_missing_components_rejected(self) -> None:
        bad = _valid_architecture_payload()
        bad["components"] = []
        with pytest.raises(ValidationError):
            ArchitectureOutput.model_validate(bad)

    def test_circular_component_dependencies_rejected(self) -> None:
        bad = _valid_architecture_payload()
        bad["components"][0]["dependencies"] = ["comp-ui"]
        with pytest.raises(ValidationError, match="Circular dependency"):
            ArchitectureOutput.model_validate(bad)

    def test_unknown_component_reference_in_module_rejected(self) -> None:
        bad = _valid_architecture_payload()
        bad["modules"][0]["component_id"] = "comp-nonexistent"
        with pytest.raises(ValidationError, match="unknown component_id"):
            ArchitectureOutput.model_validate(bad)


# ---------------------------------------------------------------------------
# ArchitectAgent execution tests
# ---------------------------------------------------------------------------


class TestArchitectAgent:
    async def test_valid_architecture_generation(self) -> None:
        payload = _valid_architecture_payload()
        adapter = MockAdapter(
            responses=[
                RawProviderResponse(
                    content=json.dumps(payload),
                    usage=UsageInfo(prompt_tokens=200, completion_tokens=450, total_tokens=650),
                    finish_reason="stop",
                    model="gemini/gemini-2.0-flash",
                )
            ]
        )
        agent = ArchitectAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(plan=_sample_plan()))

        assert result.success is True
        assert result.agent_name == AgentName.ARCHITECT
        assert result.error is None
        assert result.usage.total_tokens == 650
        assert result.metadata.provider == "gemini"
        assert len(result.output["modules"]) == 4
        assert len(result.output["interfaces"]) == 2
        assert result.output["directory_structure"]["root_name"] == "task-tracker"
        assert set(result.output["task_mappings"].keys()) == {"TASK-1", "TASK-2", "TASK-3"}

    async def test_reads_plan_from_previous_agent_outputs_fallback(self) -> None:
        adapter = MockAdapter(
            responses=[
                RawProviderResponse(
                    content=json.dumps(_valid_architecture_payload()),
                    model="gemini/gemini-2.0-flash",
                )
            ]
        )
        agent = ArchitectAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(
            _make_context(plan=_sample_plan(), use_previous_outputs=True)
        )
        assert result.success is True

    async def test_invalid_task_reference_rejected(self) -> None:
        bad_payload = _valid_architecture_payload()
        bad_payload["task_mappings"]["TASK-999"] = ["comp-api"]

        adapter = MockAdapter(
            responses=[
                RawProviderResponse(
                    content=json.dumps(bad_payload),
                    model="gemini/gemini-2.0-flash",
                )
            ]
        )
        agent = ArchitectAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(plan=_sample_plan()))

        assert result.success is False
        assert result.error is not None
        assert "TASK-999" in result.error

    async def test_omitted_planned_task_rejected(self) -> None:
        bad_payload = _valid_architecture_payload()
        del bad_payload["task_mappings"]["TASK-3"]
        bad_payload["modules"][3]["mapped_task_ids"] = []

        adapter = MockAdapter(
            responses=[
                RawProviderResponse(
                    content=json.dumps(bad_payload),
                    model="gemini/gemini-2.0-flash",
                )
            ]
        )
        agent = ArchitectAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(plan=_sample_plan()))

        assert result.success is False
        assert result.error is not None
        assert "TASK-3" in result.error

    async def test_malformed_model_response_exhausts_retries(self) -> None:
        adapter = MockAdapter(
            responses=[
                RawProviderResponse(content="{not valid json"),
                RawProviderResponse(content='{"overview": "invalid"}'),
            ]
        )
        agent = ArchitectAgent(gateway=_make_gateway(adapter, max_retries=2))
        result = await agent.execute(_make_context(plan=_sample_plan()))

        assert result.success is False
        assert result.error is not None
        assert "validation failed" in result.error.lower()
        assert len(adapter.calls) == 2

    async def test_gateway_errors_return_structured_failure(self) -> None:
        for exc in (
            LLMTimeoutError("timed out", provider="gemini"),
            LLMAuthenticationError("bad key", provider="gemini"),
            ProviderUnavailableError("unavailable", provider="gemini"),
        ):
            adapter = MockAdapter(responses=[exc, exc])
            agent = ArchitectAgent(gateway=_make_gateway(adapter, max_retries=2))
            result = await agent.execute(_make_context(plan=_sample_plan()))

            assert result.success is False
            assert result.output == {}
            assert result.error is not None
            assert result.metadata.provider == "gemini"

    async def test_missing_planner_output_fails_without_calling_gateway(self) -> None:
        adapter = MockAdapter(responses=[])
        agent = ArchitectAgent(gateway=_make_gateway(adapter))
        result = await agent.execute(_make_context(plan=None))

        assert result.success is False
        assert result.error is not None
        assert "PlannerOutput" in result.error
        assert len(adapter.calls) == 0
