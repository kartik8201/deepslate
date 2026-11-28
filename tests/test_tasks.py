"""Unit and integration tests for the DEEPSLATE Task Management module."""

import uuid
from datetime import datetime

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.errors import AppError
from backend.config import Settings
from backend.database.models import Project, TaskEvent, User, new_uuid
from backend.main import create_app
from backend.schemas.common import EventType, TaskStatus
from backend.schemas.project import CreateProjectRequest
from backend.schemas.task import CreateTaskRequest
from backend.services import project_service, task_service
from tests.conftest import auth_header, register_and_get_token


# --- Unit tests ---


def test_create_task_schema_validation() -> None:
    """Verify CreateTaskRequest enforces API_CONTRACTS.md length bounds."""
    valid = CreateTaskRequest(
        requirement="Build a FastAPI service with pytest tests.",
        model_preference="gemini/gemini-2.5-pro",
    )
    assert valid.model_preference == "gemini/gemini-2.5-pro"

    with pytest.raises(ValidationError):
        CreateTaskRequest(requirement="too short")

    with pytest.raises(ValidationError):
        CreateTaskRequest(requirement="x" * 10001)


def test_status_transition_validation() -> None:
    """Verify canonical state transition rules from API_CONTRACTS.md Section 3.2."""
    task_service.validate_status_transition(TaskStatus.PENDING, TaskStatus.QUEUED)
    task_service.validate_status_transition(TaskStatus.QUEUED, TaskStatus.PLANNING)
    task_service.validate_status_transition(TaskStatus.QUEUED, TaskStatus.CANCELLED)
    task_service.validate_status_transition(TaskStatus.TESTING, TaskStatus.COMPLETED)
    task_service.validate_status_transition(TaskStatus.FAILED, TaskStatus.QUEUED)

    for terminal in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED):
        with pytest.raises(AppError) as exc_info:
            task_service.validate_status_transition(terminal, TaskStatus.CANCELLED)
        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "INVALID_STATE_TRANSITION"


async def test_task_service_crud_and_event_sequencing(
    db_session: AsyncSession, test_settings: Settings
) -> None:
    """Verify task_service creates, lists, filters, cancels, and sequences events."""
    user = User(
        id=new_uuid(),
        email="aman-tasks@deepslate.dev",
        password_hash="hashed-password-placeholder",
    )
    db_session.add(user)
    await db_session.commit()

    project_a = await project_service.create_project(
        db_session,
        CreateProjectRequest(name="Project A"),
        user_id=user.id,
        workspaces_dir=test_settings.workspaces_dir,
    )
    project_b = await project_service.create_project(
        db_session,
        CreateProjectRequest(name="Project B"),
        user_id=user.id,
        workspaces_dir=test_settings.workspaces_dir,
    )

    task_a = await task_service.create_task(
        db_session,
        project_a,
        CreateTaskRequest(
            requirement="  Build a REST endpoint with unit tests  ",
            model_preference="  groq/llama-3.3-70b-versatile  ",
        ),
    )
    task_b = await task_service.create_task(
        db_session,
        project_b,
        CreateTaskRequest(requirement="Implement CLI helper for workspace sync"),
    )

    assert uuid.UUID(task_a.id).version == 4
    assert task_a.status == TaskStatus.QUEUED.value
    assert task_a.requirement == "Build a REST endpoint with unit tests"
    assert task_a.model_preference == "groq/llama-3.3-70b-versatile"

    all_tasks, total_all = await task_service.list_tasks(db_session, user_id=user.id)
    assert total_all == 2
    assert {t.id for t in all_tasks} == {task_a.id, task_b.id}

    filtered_proj, total_proj = await task_service.list_tasks(
        db_session, user_id=user.id, project_id=project_a.id
    )
    assert total_proj == 1
    assert filtered_proj[0].id == task_a.id

    cancelled = await task_service.cancel_task(db_session, task_a)
    assert cancelled.status == TaskStatus.CANCELLED.value

    cancelled_only, total_cancelled = await task_service.list_tasks(
        db_session, user_id=user.id, status=TaskStatus.CANCELLED
    )
    assert total_cancelled == 1
    assert cancelled_only[0].id == task_a.id

    events_stmt = (
        select(TaskEvent)
        .where(TaskEvent.task_id == task_a.id)
        .order_by(TaskEvent.sequence.asc())
    )
    events = list((await db_session.execute(events_stmt)).scalars().all())
    assert [e.sequence for e in events] == [1, 2, 3]
    assert [e.event_type for e in events] == [
        EventType.TASK_CREATED.value,
        EventType.TASK_STATUS_CHANGED.value,
        EventType.TASK_CANCELLED.value,
    ]
    assert events[0].payload["status"] == TaskStatus.QUEUED.value
    assert events[1].payload["previous_status"] == TaskStatus.QUEUED.value
    assert events[1].payload["new_status"] == TaskStatus.CANCELLED.value
    assert events[2].payload["cancelled_from_status"] == TaskStatus.QUEUED.value


# --- Integration tests ---


async def test_task_endpoints_crud_filtering_and_cancel(
    test_settings: Settings,
) -> None:
    """Verify all Task Management REST endpoints and contract envelopes."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            token = await register_and_get_token(client, email="tasks@deepslate.dev")
            headers = auth_header(token)

            p1 = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "Task Project 1"},
                    headers=headers,
                )
            ).json()["data"]
            p2 = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "Task Project 2"},
                    headers=headers,
                )
            ).json()["data"]

            create_resp = await client.post(
                f"/api/v1/projects/{p1['id']}/tasks",
                json={
                    "requirement": "Build a Python FastAPI todo service with SQLite.",
                    "model_preference": "gemini/gemini-2.5-pro",
                },
                headers=headers,
            )
            assert create_resp.status_code == 201
            create_body = create_resp.json()
            assert create_body["success"] is True
            assert create_body["message"] == "Task created and queued"
            t1 = create_body["data"]
            assert uuid.UUID(t1["task_id"]).version == 4
            assert t1["project_id"] == p1["id"]
            assert t1["status"] == "QUEUED"
            assert t1["retry_count"] == 0
            assert t1["debug_cycle_count"] == 0
            assert datetime.fromisoformat(t1["created_at"]) is not None
            assert datetime.fromisoformat(t1["updated_at"]) is not None

            t2 = (
                await client.post(
                    f"/api/v1/projects/{p2['id']}/tasks",
                    json={"requirement": "Create an asynchronous worker test suite."},
                    headers=headers,
                )
            ).json()["data"]

            # List tasks for project 1
            proj_tasks_resp = await client.get(
                f"/api/v1/projects/{p1['id']}/tasks", headers=headers
            )
            assert proj_tasks_resp.status_code == 200
            proj_tasks_body = proj_tasks_resp.json()
            assert proj_tasks_body["message"] == "Project tasks retrieved"
            assert proj_tasks_body["data"]["total"] == 1
            assert proj_tasks_body["data"]["items"][0]["task_id"] == t1["task_id"]

            # List all tasks & filter by project_id
            all_tasks_resp = await client.get("/api/v1/tasks", headers=headers)
            assert all_tasks_resp.status_code == 200
            assert all_tasks_resp.json()["data"]["total"] == 2

            filtered_resp = await client.get(
                f"/api/v1/tasks?project_id={p2['id']}", headers=headers
            )
            assert filtered_resp.status_code == 200
            assert filtered_resp.json()["data"]["total"] == 1
            assert filtered_resp.json()["data"]["items"][0]["task_id"] == t2["task_id"]

            # Get task detail
            get_resp = await client.get(f"/api/v1/tasks/{t1['task_id']}", headers=headers)
            assert get_resp.status_code == 200
            assert get_resp.json()["message"] == "Task retrieved"
            assert get_resp.json()["data"]["task_id"] == t1["task_id"]

            # Cancel task
            cancel_resp = await client.post(
                f"/api/v1/tasks/{t1['task_id']}/cancel", headers=headers
            )
            assert cancel_resp.status_code == 200
            cancel_body = cancel_resp.json()
            assert cancel_body["success"] is True
            assert cancel_body["message"] == "Task cancellation requested"
            assert cancel_body["data"]["task_id"] == t1["task_id"]
            assert cancel_body["data"]["status"] == "CANCELLED"

            # Filter by status
            cancelled_list = await client.get(
                "/api/v1/tasks?status=CANCELLED", headers=headers
            )
            assert cancelled_list.status_code == 200
            assert cancelled_list.json()["data"]["total"] == 1
            assert (
                cancelled_list.json()["data"]["items"][0]["task_id"] == t1["task_id"]
            )

            queued_list = await client.get(
                "/api/v1/tasks?status=QUEUED", headers=headers
            )
            assert queued_list.status_code == 200
            assert queued_list.json()["data"]["total"] == 1
            assert queued_list.json()["data"]["items"][0]["task_id"] == t2["task_id"]

            # Second cancel on CANCELLED task -> 409 conflict
            invalid_cancel = await client.post(
                f"/api/v1/tasks/{t1['task_id']}/cancel", headers=headers
            )
            assert invalid_cancel.status_code == 409
            assert invalid_cancel.json()["success"] is False
            assert invalid_cancel.json()["error"]["code"] == "INVALID_STATE_TRANSITION"


async def test_task_validation_not_found_and_ownership(
    test_settings: Settings,
) -> None:
    """Verify 422 validation, 404 nonexistent, and 403 unauthorized ownership checks."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            owner_token = await register_and_get_token(
                client, email="owner-tasks@deepslate.dev"
            )
            owner_headers = auth_header(owner_token)

            project = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "Owner Project"},
                    headers=owner_headers,
                )
            ).json()["data"]
            task = (
                await client.post(
                    f"/api/v1/projects/{project['id']}/tasks",
                    json={"requirement": "Valid requirement for ownership test."},
                    headers=owner_headers,
                )
            ).json()["data"]

            # Validation errors
            short_req = await client.post(
                f"/api/v1/projects/{project['id']}/tasks",
                json={"requirement": "short"},
                headers=owner_headers,
            )
            assert short_req.status_code == 422
            assert short_req.json()["error"]["code"] == "VALIDATION_ERROR"

            whitespace_req = await client.post(
                f"/api/v1/projects/{project['id']}/tasks",
                json={"requirement": "          "},
                headers=owner_headers,
            )
            assert whitespace_req.status_code == 422
            assert whitespace_req.json()["error"]["code"] == "VALIDATION_ERROR"

            # Nonexistent project & task
            missing_proj = await client.post(
                "/api/v1/projects/non-existent-project/tasks",
                json={"requirement": "Valid requirement for missing project."},
                headers=owner_headers,
            )
            assert missing_proj.status_code == 404
            assert missing_proj.json()["error"]["code"] == "NOT_FOUND"

            missing_proj_list = await client.get(
                "/api/v1/projects/non-existent-project/tasks", headers=owner_headers
            )
            assert missing_proj_list.status_code == 404

            missing_task = await client.get(
                "/api/v1/tasks/non-existent-task", headers=owner_headers
            )
            assert missing_task.status_code == 404
            assert missing_task.json()["error"]["code"] == "NOT_FOUND"

            missing_cancel = await client.post(
                "/api/v1/tasks/non-existent-task/cancel", headers=owner_headers
            )
            assert missing_cancel.status_code == 404
            assert missing_cancel.json()["error"]["code"] == "NOT_FOUND"

            # Unauthorized access by another user
            other_token = await register_and_get_token(
                client, email="other-tasks@deepslate.dev"
            )
            other_headers = auth_header(other_token)

            forbidden_create = await client.post(
                f"/api/v1/projects/{project['id']}/tasks",
                json={"requirement": "Unauthorized task creation attempt."},
                headers=other_headers,
            )
            assert forbidden_create.status_code == 403
            assert forbidden_create.json()["error"]["code"] == "FORBIDDEN"

            forbidden_list = await client.get(
                f"/api/v1/projects/{project['id']}/tasks", headers=other_headers
            )
            assert forbidden_list.status_code == 403

            forbidden_get = await client.get(
                f"/api/v1/tasks/{task['task_id']}", headers=other_headers
            )
            assert forbidden_get.status_code == 403

            forbidden_cancel = await client.post(
                f"/api/v1/tasks/{task['task_id']}/cancel", headers=other_headers
            )
            assert forbidden_cancel.status_code == 403


async def test_tasks_persist_across_app_restart(test_settings: Settings) -> None:
    """Verify created tasks and status updates persist across app restarts."""
    app_before = create_app(test_settings)
    created = None
    async with app_before.router.lifespan_context(app_before):
        transport = ASGITransport(app=app_before)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            token = await register_and_get_token(
                client, email="persist-task@deepslate.dev"
            )
            headers = auth_header(token)
            project = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "Persist Project"},
                    headers=headers,
                )
            ).json()["data"]
            created = (
                await client.post(
                    f"/api/v1/projects/{project['id']}/tasks",
                    json={"requirement": "Build persistent task storage."},
                    headers=headers,
                )
            ).json()["data"]

    app_after = create_app(test_settings)
    async with app_after.router.lifespan_context(app_after):
        transport = ASGITransport(app=app_after)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            login_resp = await client.post(
                "/api/v1/auth/login",
                json={
                    "email": "persist-task@deepslate.dev",
                    "password": "TestPassword123!",
                },
            )
            token2 = login_resp.json()["data"]["access_token"]
            headers2 = auth_header(token2)

            detail_resp = await client.get(
                f"/api/v1/tasks/{created['task_id']}", headers=headers2
            )
            assert detail_resp.status_code == 200
            assert detail_resp.json()["data"]["status"] == "QUEUED"
            assert (
                detail_resp.json()["data"]["requirement"]
                == "Build persistent task storage."
            )
