"""End-to-end integration tests for TaskWorker + Task API lifecycle."""

import asyncio

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import Settings
from backend.database.database import configure_database
from backend.database.models import Project, Task, User, new_uuid
from backend.main import create_app
from backend.schemas.common import EventType, TaskStatus
from backend.schemas.project import CreateProjectRequest
from backend.schemas.task import CreateTaskRequest
from backend.services import project_service, task_service
from tests.conftest import auth_header, register_and_get_token


async def _wait_for_task_status(
    client: AsyncClient,
    task_id: str,
    headers: dict[str, str],
    expected_statuses: set[str],
    *,
    timeout: float = 3.0,
) -> dict:
    """Poll GET /api/v1/tasks/{task_id} until status enters expected_statuses."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        resp = await client.get(f"/api/v1/tasks/{task_id}", headers=headers)
        assert resp.status_code == 200
        data = resp.json()["data"]
        if data["status"] in expected_statuses:
            return data
        await asyncio.sleep(0.03)
    raise AssertionError(
        f"Task {task_id} did not reach {expected_statuses} within {timeout}s"
    )


async def test_e2e_task_creation_triggers_worker_to_completed(
    test_settings: Settings,
) -> None:
    """POST /tasks -> worker claims (PLANNING) -> orchestrator -> COMPLETED + events."""
    executed_task_ids: list[str] = []

    class PipelineOrchestrator:
        async def run_task(self, task_id: str) -> None:
            executed_task_ids.append(task_id)
            _engine, session_factory = configure_database(test_settings.database_url)
            async with session_factory() as db:
                for stage in (
                    TaskStatus.ARCHITECTING,
                    TaskStatus.DEVELOPING,
                    TaskStatus.EXECUTING,
                    TaskStatus.TESTING,
                ):
                    await task_service.transition_task_status(
                        db, task_id, stage, reason=f"Entered {stage.value}"
                    )
                await task_service.transition_task_status(
                    db,
                    task_id,
                    TaskStatus.COMPLETED,
                    reason="Pipeline completed",
                    extra_event_type=EventType.TASK_COMPLETED,
                    extra_event_payload={"artifact_count": 0, "duration_ms": 10},
                )

    app = create_app(test_settings, orchestrator=PipelineOrchestrator())
    async with app.router.lifespan_context(app):
        assert app.state.task_worker.is_running is True
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            token = await register_and_get_token(client, email="worker-ok@deepslate.dev")
            headers = auth_header(token)

            proj = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "Worker E2E Project"},
                    headers=headers,
                )
            ).json()["data"]

            create_resp = await client.post(
                f"/api/v1/projects/{proj['id']}/tasks",
                json={"requirement": "Build a FastAPI service via background worker."},
                headers=headers,
            )
            assert create_resp.status_code == 201
            created = create_resp.json()["data"]
            assert created["status"] == "QUEUED"
            task_id = created["task_id"]

            final_task = await _wait_for_task_status(
                client, task_id, headers, {"COMPLETED"}
            )
            assert final_task["status"] == "COMPLETED"
            assert executed_task_ids == [task_id]

            events_resp = await client.get(
                f"/api/v1/tasks/{task_id}/events", headers=headers
            )
            assert events_resp.status_code == 200
            events = events_resp.json()["data"]["events"]
            assert [e["sequence"] for e in events] == list(range(1, len(events) + 1))
            assert events[0]["type"] == EventType.TASK_CREATED.value
            assert events[1]["type"] == EventType.TASK_STATUS_CHANGED.value
            assert events[1]["data"]["previous_status"] == "QUEUED"
            assert events[1]["data"]["new_status"] == "PLANNING"
            assert events[-1]["type"] == EventType.TASK_COMPLETED.value


async def test_e2e_worker_marks_failed_on_error_and_supports_retry(
    test_settings: Settings,
) -> None:
    """Orchestrator failure transitions task to FAILED with error_message; retry re-runs it."""
    attempts = 0

    class FlakyOrchestrator:
        async def run_task(self, task_id: str) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("LLM provider timeout")
            _engine, session_factory = configure_database(test_settings.database_url)
            async with session_factory() as db:
                for stage in (
                    TaskStatus.ARCHITECTING,
                    TaskStatus.DEVELOPING,
                    TaskStatus.TESTING,
                    TaskStatus.COMPLETED,
                ):
                    await task_service.transition_task_status(db, task_id, stage)

    app = create_app(test_settings, orchestrator=FlakyOrchestrator())
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            token = await register_and_get_token(
                client, email="worker-fail@deepslate.dev"
            )
            headers = auth_header(token)

            proj = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "Worker Failure Project"},
                    headers=headers,
                )
            ).json()["data"]

            task_id = (
                await client.post(
                    f"/api/v1/projects/{proj['id']}/tasks",
                    json={"requirement": "Trigger orchestrator failure then retry."},
                    headers=headers,
                )
            ).json()["data"]["task_id"]

            failed_task = await _wait_for_task_status(
                client, task_id, headers, {"FAILED"}
            )
            assert failed_task["error_message"] == "LLM provider timeout"

            events = (
                await client.get(f"/api/v1/tasks/{task_id}/events", headers=headers)
            ).json()["data"]["events"]
            assert any(
                e["type"] == EventType.TASK_FAILED.value
                and e["data"]["message"] == "LLM provider timeout"
                for e in events
            )

            # Retry should wake the worker and run attempt #2 to COMPLETED
            retry_resp = await client.post(
                f"/api/v1/tasks/{task_id}/retry", headers=headers
            )
            assert retry_resp.status_code == 200
            completed_task = await _wait_for_task_status(
                client, task_id, headers, {"COMPLETED"}
            )
            assert completed_task["status"] == "COMPLETED"
            assert attempts == 2


async def test_e2e_worker_respects_cancellation(test_settings: Settings) -> None:
    """Cancelling an active task stops further execution and preserves CANCELLED."""
    started_event = asyncio.Event()
    release_event = asyncio.Event()
    continued_after_cancel = False

    class CancellableOrchestrator:
        async def run_task(self, task_id: str) -> None:
            nonlocal continued_after_cancel
            started_event.set()
            await release_event.wait()

            _engine, session_factory = configure_database(test_settings.database_url)
            async with session_factory() as db:
                if await task_service.is_task_cancelled(db, task_id):
                    return
                continued_after_cancel = True
                await task_service.transition_task_status(
                    db, task_id, TaskStatus.ARCHITECTING
                )

    app = create_app(test_settings, orchestrator=CancellableOrchestrator())
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            token = await register_and_get_token(
                client, email="worker-cancel@deepslate.dev"
            )
            headers = auth_header(token)

            proj = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "Worker Cancel Project"},
                    headers=headers,
                )
            ).json()["data"]

            task_id = (
                await client.post(
                    f"/api/v1/projects/{proj['id']}/tasks",
                    json={"requirement": "Task that will be cancelled mid-flight."},
                    headers=headers,
                )
            ).json()["data"]["task_id"]

            await asyncio.wait_for(started_event.wait(), timeout=2.0)

            cancel_resp = await client.post(
                f"/api/v1/tasks/{task_id}/cancel", headers=headers
            )
            assert cancel_resp.status_code == 200
            assert cancel_resp.json()["data"]["status"] == "CANCELLED"

            release_event.set()
            await asyncio.sleep(0.1)

            detail = (
                await client.get(f"/api/v1/tasks/{task_id}", headers=headers)
            ).json()["data"]
            assert detail["status"] == "CANCELLED"
            assert continued_after_cancel is False


async def test_startup_recovery_sweeps_interrupted_tasks_only(
    db_session: AsyncSession, test_settings: Settings
) -> None:
    """recover_interrupted_tasks marks PLANNING tasks FAILED and leaves QUEUED intact."""
    user = User(id=new_uuid(), email="recover@deepslate.dev", password_hash="x")
    db_session.add(user)
    await db_session.commit()

    project = await project_service.create_project(
        db_session,
        CreateProjectRequest(name="Recovery Project"),
        user_id=user.id,
        workspaces_dir=test_settings.workspaces_dir,
    )
    t_active = await task_service.create_task(
        db_session,
        project,
        CreateTaskRequest(requirement="Active task interrupted by restart."),
    )
    t_queued = await task_service.create_task(
        db_session,
        project,
        CreateTaskRequest(requirement="Queued task waiting after restart."),
    )

    claimed = await task_service.claim_next_queued_task(db_session)
    assert claimed is not None and claimed.id == t_active.id
    assert claimed.status == TaskStatus.PLANNING.value

    recovered_count = await task_service.recover_interrupted_tasks(db_session)
    assert recovered_count == 1

    refreshed_active = await task_service.get_task_by_id(db_session, t_active.id)
    refreshed_queued = await task_service.get_task_by_id(db_session, t_queued.id)
    assert refreshed_active is not None
    assert refreshed_active.status == TaskStatus.FAILED.value
    assert refreshed_queued is not None
    assert refreshed_queued.status == TaskStatus.QUEUED.value
