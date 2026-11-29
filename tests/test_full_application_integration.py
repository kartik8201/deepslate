"""Unified end-to-end integration test across Auth -> Projects -> Tasks -> Worker -> Orchestrator -> Tools -> Files."""

from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import UUID
import zipfile

from httpx import ASGITransport, AsyncClient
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
    TestResult as AgentTestResult,
    TestingOutput,
)
from backend.config import Settings
from backend.database.database import configure_database
from backend.llm.schemas import GenerateRequest, GenerateResponse
from backend.main import create_app
from backend.ops.runtime import ProductionRuntimeCoordinator
from backend.schemas.common import TaskStatus
from backend.services.orchestrator_adapter import OrchestratorTaskAdapter
from backend.tools import (
    TestingManager,
    ToolRegistry,
    WorkspaceAccessBinding,
    WorkspaceActor,
)
from tests.conftest import auth_header, register_and_get_token
from tests.test_agent_execution_integration import LocalPytestTerminal


class _ScriptedGateway:
    def __init__(self, responses: list[object]) -> None:
        self._responses = list(responses)

    async def generate(self, request: GenerateRequest) -> GenerateResponse:
        if not self._responses:
            raise AssertionError(f"Unexpected extra LLM request: {request.agent_name}")
        parsed = self._responses.pop(0)
        return GenerateResponse(
            content=parsed.model_dump_json(),  # type: ignore[attr-defined]
            parsed=parsed,
            provider="gemini",
            model="gemini/gemini-2.0-flash",
            finish_reason="stop",
            latency_ms=4,
        )


def _scripted_outputs() -> list[object]:
    plan = PlannerOutput(
        project_summary="Calculator utility with unit test",
        requirements=RequirementsSummary(
            functional=["Implement add(a, b)"],
            technical=["Create src/calc.py, tests/test_calc.py, pytest.ini"],
        ),
        architecture_overview="Modular Python package",
        tasks=[
            PlannedTask(
                task_id="TASK-1",
                task_title="Create calculator module and tests",
                description="Write calculator implementation and test",
                expected_files=["pytest.ini", "src/calc.py", "tests/test_calc.py"],
                acceptance_criteria=["add(2, 3) == 5 passes pytest"],
            )
        ],
    )
    arch = ArchitectureOutput(
        overview=ArchitectureOverview(
            summary="Python calculator",
            architectural_style="Modular script",
            confirmed_requirements=["add(2, 3) == 5"],
        ),
        components=[
            ComponentDefinition(
                component_id="COMP-1",
                name="Calc",
                layer="backend",
                responsibility="Arithmetic helpers",
            )
        ],
        modules=[
            ModuleDefinition(
                module_name="calc",
                component_id="COMP-1",
                responsibility="add()",
                files=["pytest.ini", "src/calc.py", "tests/test_calc.py"],
                mapped_task_ids=["TASK-1"],
            )
        ],
        technology_decisions=[
            TechnologyDecision(
                category="language",
                choice="Python 3",
                rationale="Requested runtime",
                is_confirmed_requirement=True,
            )
        ],
        directory_structure=DirectoryStructure(
            root_name="calc",
            directories=["src", "tests"],
            key_files=["pytest.ini", "src/calc.py", "tests/test_calc.py"],
            tree_summary="calc/ (src/, tests/)",
        ),
        task_mappings={"TASK-1": ["COMP-1"]},
    )
    dev = DeveloperOutput(
        task_id="TASK-1",
        implementation_summary="Implemented add(a, b) and pytest suite",
        generated_files=[
            GeneratedFile(path="pytest.ini", content="[pytest]\n", language="ini", purpose="Pytest config"),
            GeneratedFile(
                path="src/calc.py",
                content="def add(a: int, b: int) -> int:\n    return a + b\n",
                language="python",
                purpose="Calculator module",
            ),
            GeneratedFile(
                path="tests/test_calc.py",
                content="from src.calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
                language="python",
                purpose="Calculator test",
            ),
        ],
    )
    tester = TestingOutput(
        task_id="TASK-1",
        testing_summary="Calculator behavior verified",
        test_cases=[
            TestCase(
                test_name="test_add",
                description="Verify addition",
                acceptance_criterion="add(2, 3) == 5",
                expected_result="5",
                test_steps=["Call add(2, 3)"],
            )
        ],
        results=[
            AgentTestResult(
                test_name="test_add",
                status="verified",
                severity="info",
                finding="Matches specification",
                evidence="add returns a + b",
                is_verified=True,
            )
        ],
        overall_assessment="pass",
    )
    return [plan, arch, dev, tester]


@pytest.mark.asyncio
async def test_unified_full_application_pipeline_end_to_end(tmp_path: Path) -> None:
    """Tests Auth -> Project -> Task -> Worker -> OrchestratorAdapter -> ToolRegistry -> Files -> Export."""
    db_file = tmp_path / "unified.db"
    settings = Settings(
        app_env="test",
        database_url=f"sqlite+aiosqlite:///{db_file.as_posix()}",
        jwt_secret_key="test-secret-key-for-deepslate-phase-1-only",
        workspaces_dir=tmp_path / "workspaces",
        artifacts_dir=tmp_path / "artifacts",
        backups_dir=tmp_path / "backups",
        logs_dir=tmp_path / "logs",
    )
    _engine, session_factory = configure_database(settings.database_url)
    coordinator = ProductionRuntimeCoordinator(settings)
    local_term = LocalPytestTerminal(coordinator.filesystem)
    local_testing = TestingManager(terminal_manager=local_term, filesystem_manager=coordinator.filesystem)

    class _AdapterWrapper:
        def __init__(self) -> None:
            self._inner: OrchestratorTaskAdapter | None = None

        async def run_task(self, task_id: str) -> None:
            registry = ToolRegistry(
                filesystem_manager=coordinator.filesystem,
                terminal_manager=local_term,
                testing_manager=local_testing,
                workspace_guard=coordinator.lifecycle_manager,
            )
            self._inner = OrchestratorTaskAdapter(
                settings=settings,
                session_factory=session_factory,
                coordinator=coordinator,
                gateway=_ScriptedGateway(_scripted_outputs()),  # type: ignore[arg-type]
                tool_registry=registry,
            )
            await self._inner.run_task(task_id)

    app = create_app(settings, orchestrator=_AdapterWrapper())
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            token = await register_and_get_token(client, email="unified-e2e@deepslate.dev")
            headers = auth_header(token)

            # Login with registered credentials
            login_resp = await client.post(
                "/api/v1/auth/login",
                json={"email": "unified-e2e@deepslate.dev", "password": "TestPassword123!"},
            )
            assert login_resp.status_code == 200
            user_id = login_resp.json()["data"]["user"]["id"]

            # Create project
            proj_resp = await client.post(
                "/api/v1/projects",
                json={"name": "Unified Calc"},
                headers=headers,
            )
            assert proj_resp.status_code == 201
            project = proj_resp.json()["data"]
            project_id = project["id"]
            workspace_id = project["workspace_id"]

            # Submit task (Frontend -> Backend API -> TaskWorker -> OrchestratorAdapter)
            task_resp = await client.post(
                f"/api/v1/projects/{project_id}/tasks",
                json={"requirement": "Build a Python calculator with add(a, b) and pytest test."},
                headers=headers,
            )
            assert task_resp.status_code == 201
            task_id = task_resp.json()["data"]["task_id"]

            # Poll GET /tasks/{id} until COMPLETED (matching Frontend polling loop)
            final_task = None
            for _ in range(60):
                poll = await client.get(f"/api/v1/tasks/{task_id}", headers=headers)
                assert poll.status_code == 200
                data = poll.json()["data"]
                if data["status"] in {TaskStatus.COMPLETED.value, TaskStatus.FAILED.value}:
                    final_task = data
                    break
                await asyncio.sleep(0.1)

            assert final_task is not None
            assert final_task["status"] == TaskStatus.COMPLETED.value

            # Verify persisted checkpoint_data in SQLite
            from backend.database.models import Task as TaskModel

            async with session_factory() as db:
                db_task = await db.get(TaskModel, task_id)
                assert db_task is not None
                assert db_task.checkpoint_data is not None
                assert str(db_task.checkpoint_data["git_checkpoint"]).startswith("checkpoint/")

            # Events available for Frontend activity feed polling
            events_resp = await client.get(f"/api/v1/tasks/{task_id}/events", headers=headers)
            assert events_resp.status_code == 200
            event_types = [e["type"] for e in events_resp.json()["data"]["events"]]
            assert "agent.started" in event_types
            assert "tool.completed" in event_types
            assert "task.completed" in event_types

            # Files API lists & reads generated source code inside workspace
            root_files = await client.get(f"/api/v1/projects/{project_id}/files", headers=headers)
            assert root_files.status_code == 200
            root_paths = {entry["path"] for entry in root_files.json()["data"]["entries"]}
            assert "src" in root_paths and "tests" in root_paths and "pytest.ini" in root_paths

            src_files = await client.get(
                f"/api/v1/projects/{project_id}/files",
                params={"path": "src"},
                headers=headers,
            )
            assert src_files.status_code == 200
            assert "src/calc.py" in {e["path"] for e in src_files.json()["data"]["entries"]}

            calc_resp = await client.get(
                f"/api/v1/projects/{project_id}/files/content",
                params={"path": "src/calc.py"},
                headers=headers,
            )
            assert calc_resp.status_code == 200
            assert "return a + b" in calc_resp.json()["data"]["content"]

            # Real pytest ran inside LocalPytestTerminal via TestingManager
            assert any("pytest" in " ".join(cmd) for cmd in local_term.commands_seen)

            # Export artifact package verified via WorkspaceLifecycleManager
            export_res = await coordinator.lifecycle_manager.export_workspace(
                actor=WorkspaceActor(user_id=user_id, is_system=False),
                access=WorkspaceAccessBinding(
                    project_id=UUID(project_id),
                    owner_user_id=user_id,
                    workspace_id=workspace_id,
                ),
            )
            assert export_res.verified is True
            with zipfile.ZipFile(export_res.archive_path, "r") as zf:
                assert "src/calc.py" in set(zf.namelist())
