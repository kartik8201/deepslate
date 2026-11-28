"""Comprehensive tests for JWT Authentication, Task Retry, and Task Events APIs."""

import time
import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import Settings
from backend.database.models import User, new_uuid
from backend.main import create_app
from backend.schemas.common import EventType, TaskStatus
from backend.services import auth_service, task_service
from backend.services.security import hash_password
from tests.conftest import auth_header, register_and_get_token


# ---------------------------------------------------------------------------
# Phase B — Authentication Endpoints
# ---------------------------------------------------------------------------


async def test_auth_register_success(test_settings: Settings) -> None:
    """POST /auth/register with valid data returns 201 and AuthTokenResponse."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.post(
                "/api/v1/auth/register",
                json={"email": "kartik@deepslate.dev", "password": "StrongPass123!"},
            )
            assert resp.status_code == 201
            body = resp.json()
            assert body["success"] is True
            assert body["message"] == "User registered successfully"
            data = body["data"]
            assert "access_token" in data
            assert data["token_type"] == "bearer"
            assert uuid.UUID(data["user"]["id"]).version == 4
            assert data["user"]["email"] == "kartik@deepslate.dev"
            assert "created_at" in data["user"]
            # Must never expose password_hash
            assert "password_hash" not in str(data)
            assert "password" not in str(data)


async def test_auth_register_duplicate_email(test_settings: Settings) -> None:
    """POST /auth/register with duplicate email returns 409 CONFLICT."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            await client.post(
                "/api/v1/auth/register",
                json={"email": "dupe@deepslate.dev", "password": "StrongPass123!"},
            )
            resp = await client.post(
                "/api/v1/auth/register",
                json={"email": "dupe@deepslate.dev", "password": "DifferentPass456!"},
            )
            assert resp.status_code == 409
            assert resp.json()["error"]["code"] == "CONFLICT"


async def test_auth_login_success(test_settings: Settings) -> None:
    """POST /auth/login with correct credentials returns 200 and a valid token."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            await client.post(
                "/api/v1/auth/register",
                json={"email": "login@deepslate.dev", "password": "LoginPass123!"},
            )
            resp = await client.post(
                "/api/v1/auth/login",
                json={"email": "login@deepslate.dev", "password": "LoginPass123!"},
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["success"] is True
            assert body["message"] == "Login successful"
            data = body["data"]
            assert "access_token" in data
            assert data["token_type"] == "bearer"
            assert data["user"]["email"] == "login@deepslate.dev"
            assert "password_hash" not in str(data)


async def test_auth_login_wrong_password(test_settings: Settings) -> None:
    """POST /auth/login with wrong password returns 401 UNAUTHORIZED."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            await client.post(
                "/api/v1/auth/register",
                json={"email": "badpass@deepslate.dev", "password": "CorrectPass123!"},
            )
            resp = await client.post(
                "/api/v1/auth/login",
                json={"email": "badpass@deepslate.dev", "password": "WrongPass999!"},
            )
            assert resp.status_code == 401
            assert resp.json()["error"]["code"] == "UNAUTHORIZED"


async def test_auth_login_unknown_email(test_settings: Settings) -> None:
    """POST /auth/login with unknown email returns 401 UNAUTHORIZED."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.post(
                "/api/v1/auth/login",
                json={"email": "nobody@deepslate.dev", "password": "SomePass123!"},
            )
            assert resp.status_code == 401
            assert resp.json()["error"]["code"] == "UNAUTHORIZED"


async def test_auth_me_success(test_settings: Settings) -> None:
    """GET /auth/me with a valid token returns the authenticated user's profile."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            token = await register_and_get_token(client, email="me@deepslate.dev")
            resp = await client.get(
                "/api/v1/auth/me", headers=auth_header(token)
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["success"] is True
            assert body["message"] == "Authenticated user retrieved"
            assert body["data"]["email"] == "me@deepslate.dev"
            assert "password_hash" not in str(body)


async def test_auth_missing_token_returns_401(test_settings: Settings) -> None:
    """Protected endpoints return 401 when Authorization header is absent."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # /auth/me
            resp = await client.get("/api/v1/auth/me")
            assert resp.status_code == 401
            assert resp.json()["error"]["code"] == "UNAUTHORIZED"

            # /projects
            resp2 = await client.get("/api/v1/projects")
            assert resp2.status_code == 401

            # /tasks
            resp3 = await client.get("/api/v1/tasks")
            assert resp3.status_code == 401


async def test_auth_invalid_token_returns_401(test_settings: Settings) -> None:
    """Requests with a malformed or forged token return 401 UNAUTHORIZED."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            bad_headers = {"Authorization": "Bearer this.is.not.a.valid.jwt"}
            resp = await client.get("/api/v1/auth/me", headers=bad_headers)
            assert resp.status_code == 401

            # Token signed with wrong key
            forged = jwt.encode(
                {"sub": new_uuid(), "email": "x@x.com", "exp": int(time.time()) + 3600},
                "wrong-secret-key-completely-wrong",
                algorithm="HS256",
            )
            resp2 = await client.get(
                "/api/v1/auth/me",
                headers={"Authorization": f"Bearer {forged}"},
            )
            assert resp2.status_code == 401


async def test_auth_expired_token_returns_401(test_settings: Settings) -> None:
    """An expired JWT token returns 401 UNAUTHORIZED."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # Register first to get a real user_id
            reg = await client.post(
                "/api/v1/auth/register",
                json={"email": "expired@deepslate.dev", "password": "ExpiryTest123!"},
            )
            user_id = reg.json()["data"]["user"]["id"]

            expired_token = jwt.encode(
                {
                    "sub": user_id,
                    "email": "expired@deepslate.dev",
                    "exp": int((datetime.now(UTC) - timedelta(hours=1)).timestamp()),
                    "iat": int((datetime.now(UTC) - timedelta(hours=2)).timestamp()),
                },
                test_settings.jwt_secret_key,
                algorithm=test_settings.jwt_algorithm,
            )
            resp = await client.get(
                "/api/v1/auth/me",
                headers={"Authorization": f"Bearer {expired_token}"},
            )
            assert resp.status_code == 401
            assert resp.json()["error"]["code"] == "UNAUTHORIZED"


async def test_password_hash_never_returned(test_settings: Settings) -> None:
    """Password hashes must never appear in any API response body."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            reg_resp = await client.post(
                "/api/v1/auth/register",
                json={"email": "nohash@deepslate.dev", "password": "HashTest123!"},
            )
            assert "password_hash" not in reg_resp.text
            assert "password" not in reg_resp.json()["data"]["user"]

            login_resp = await client.post(
                "/api/v1/auth/login",
                json={"email": "nohash@deepslate.dev", "password": "HashTest123!"},
            )
            assert "password_hash" not in login_resp.text
            assert "password" not in login_resp.json()["data"]["user"]

            token = reg_resp.json()["data"]["access_token"]
            me_resp = await client.get(
                "/api/v1/auth/me", headers=auth_header(token)
            )
            assert "password_hash" not in me_resp.text
            assert "password" not in me_resp.json()["data"]


# ---------------------------------------------------------------------------
# Phase C — Cross-User Authorization
# ---------------------------------------------------------------------------


async def test_user_a_cannot_access_user_b_resources(test_settings: Settings) -> None:
    """User A cannot read, modify, or cancel resources belonging to User B."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            token_a = await register_and_get_token(client, email="userA@deepslate.dev")
            token_b = await register_and_get_token(client, email="userB@deepslate.dev")
            headers_a = auth_header(token_a)
            headers_b = auth_header(token_b)

            # User B creates a project and task
            proj_b = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "User B Project"},
                    headers=headers_b,
                )
            ).json()["data"]
            task_b = (
                await client.post(
                    f"/api/v1/projects/{proj_b['id']}/tasks",
                    json={"requirement": "Build something for User B."},
                    headers=headers_b,
                )
            ).json()["data"]

            # User A cannot access User B's project
            assert (
                await client.get(
                    f"/api/v1/projects/{proj_b['id']}", headers=headers_a
                )
            ).status_code == 403

            # User A cannot list User B's project tasks
            assert (
                await client.get(
                    f"/api/v1/projects/{proj_b['id']}/tasks", headers=headers_a
                )
            ).status_code == 403

            # User A cannot access User B's task
            assert (
                await client.get(
                    f"/api/v1/tasks/{task_b['task_id']}", headers=headers_a
                )
            ).status_code == 403

            # User A cannot cancel User B's task
            assert (
                await client.post(
                    f"/api/v1/tasks/{task_b['task_id']}/cancel", headers=headers_a
                )
            ).status_code == 403

            # User A cannot access User B's task events
            assert (
                await client.get(
                    f"/api/v1/tasks/{task_b['task_id']}/events", headers=headers_a
                )
            ).status_code == 403

            # User B's global tasks list does NOT include User A's resources
            # (User A creates a task)
            proj_a = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "User A Project"},
                    headers=headers_a,
                )
            ).json()["data"]
            task_a_data = (
                await client.post(
                    f"/api/v1/projects/{proj_a['id']}/tasks",
                    json={"requirement": "Build something for User A."},
                    headers=headers_a,
                )
            ).json()["data"]

            # User B's global task list should only have task_b
            b_tasks = (
                await client.get("/api/v1/tasks", headers=headers_b)
            ).json()["data"]
            task_ids_b = {t["task_id"] for t in b_tasks["items"]}
            assert task_b["task_id"] in task_ids_b
            assert task_a_data["task_id"] not in task_ids_b


# ---------------------------------------------------------------------------
# Phase D — Task Retry API
# ---------------------------------------------------------------------------


async def test_retry_failed_task_success(test_settings: Settings) -> None:
    """POST /tasks/{id}/retry transitions FAILED -> QUEUED and resets counters."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            token = await register_and_get_token(client, email="retry@deepslate.dev")
            headers = auth_header(token)

            proj = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "Retry Project"},
                    headers=headers,
                )
            ).json()["data"]
            task = (
                await client.post(
                    f"/api/v1/projects/{proj['id']}/tasks",
                    json={"requirement": "Task that will be failed and retried."},
                    headers=headers,
                )
            ).json()["data"]
            task_id = task["task_id"]

            # Set the task to FAILED directly in the same DB
            from sqlalchemy import update as upd_
            from backend.database.models import Task as _T, utc_now as _now
            from backend.database.database import configure_database

            engine2, sm2 = configure_database(test_settings.database_url)
            async with sm2() as direct_db:
                await direct_db.execute(
                    upd_(_T)
                    .where(_T.id == task_id)
                    .values(
                        status="FAILED",
                        retry_count=2,
                        debug_cycle_count=3,
                        error_message="Simulated failure",
                        updated_at=_now(),
                    )
                )
                await direct_db.commit()

            retry_resp = await client.post(
                f"/api/v1/tasks/{task_id}/retry", headers=headers
            )
            assert retry_resp.status_code == 200
            body = retry_resp.json()
            assert body["success"] is True
            assert body["message"] == "Task re-queued for execution"
            data = body["data"]
            assert data["task_id"] == task_id
            assert data["status"] == "QUEUED"
            assert data["retry_count"] == 0
            assert data["debug_cycle_count"] == 0

            # Verify task detail reflects the reset
            detail = await client.get(f"/api/v1/tasks/{task_id}", headers=headers)
            assert detail.json()["data"]["status"] == "QUEUED"
            assert detail.json()["data"]["retry_count"] == 0
            assert detail.json()["data"]["debug_cycle_count"] == 0


async def test_retry_non_failed_task_returns_409(test_settings: Settings) -> None:
    """POST /tasks/{id}/retry on a non-FAILED task returns 409 CONFLICT."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            token = await register_and_get_token(client, email="retry409@deepslate.dev")
            headers = auth_header(token)

            proj = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "Retry 409 Project"},
                    headers=headers,
                )
            ).json()["data"]
            task = (
                await client.post(
                    f"/api/v1/projects/{proj['id']}/tasks",
                    json={"requirement": "Task that cannot be retried yet."},
                    headers=headers,
                )
            ).json()["data"]

            # Task is QUEUED — retrying should fail
            resp = await client.post(
                f"/api/v1/tasks/{task['task_id']}/retry", headers=headers
            )
            assert resp.status_code == 409
            assert resp.json()["error"]["code"] == "INVALID_STATE_TRANSITION"

            # Cancel it, then retry a CANCELLED task — also invalid
            await client.post(
                f"/api/v1/tasks/{task['task_id']}/cancel", headers=headers
            )
            resp2 = await client.post(
                f"/api/v1/tasks/{task['task_id']}/retry", headers=headers
            )
            assert resp2.status_code == 409


async def test_retry_records_task_event(
    db_session: AsyncSession, test_settings: Settings
) -> None:
    """retry_task() records a STATUS_CHANGED TaskEvent with incremented sequence."""
    from backend.database.models import Project, Task, TaskEvent, User, new_uuid
    from backend.schemas.project import CreateProjectRequest
    from backend.schemas.task import CreateTaskRequest
    from sqlalchemy import select as sel_
    from backend.services import project_service, task_service

    user = User(id=new_uuid(), email="retry-ev@deepslate.dev", password_hash="x")
    db_session.add(user)
    await db_session.commit()

    project = await project_service.create_project(
        db_session,
        CreateProjectRequest(name="Retry Event Project"),
        user_id=user.id,
        workspaces_dir=test_settings.workspaces_dir,
    )
    task = await task_service.create_task(
        db_session,
        project,
        CreateTaskRequest(requirement="Test retry event sequencing correctly."),
    )
    # Manually set to FAILED
    task.status = "FAILED"
    task.retry_count = 1
    task.debug_cycle_count = 2
    db_session.add(task)
    await db_session.commit()
    await db_session.refresh(task)

    before_seq_stmt = sel_(TaskEvent).where(TaskEvent.task_id == task.id)
    before_events = list((await db_session.execute(before_seq_stmt)).scalars().all())
    before_count = len(before_events)

    retried = await task_service.retry_task(db_session, task)
    assert retried.status == TaskStatus.QUEUED.value
    assert retried.retry_count == 0
    assert retried.debug_cycle_count == 0

    after_events_stmt = (
        sel_(TaskEvent)
        .where(TaskEvent.task_id == task.id)
        .order_by(TaskEvent.sequence.asc())
    )
    after_events = list((await db_session.execute(after_events_stmt)).scalars().all())
    assert len(after_events) == before_count + 1

    new_event = after_events[-1]
    assert new_event.event_type == EventType.TASK_STATUS_CHANGED.value
    assert new_event.sequence == before_count + 1
    assert new_event.payload["previous_status"] == "FAILED"
    assert new_event.payload["new_status"] == "QUEUED"


async def test_retry_unauthorized(test_settings: Settings) -> None:
    """User A cannot retry User B's task."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            token_b = await register_and_get_token(
                client, email="retry-b@deepslate.dev"
            )
            headers_b = auth_header(token_b)
            token_a = await register_and_get_token(
                client, email="retry-a@deepslate.dev"
            )
            headers_a = auth_header(token_a)

            proj = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "B Retry Project"},
                    headers=headers_b,
                )
            ).json()["data"]
            task = (
                await client.post(
                    f"/api/v1/projects/{proj['id']}/tasks",
                    json={"requirement": "Task belonging to user B only."},
                    headers=headers_b,
                )
            ).json()["data"]

            resp = await client.post(
                f"/api/v1/tasks/{task['task_id']}/retry", headers=headers_a
            )
            assert resp.status_code == 403


# ---------------------------------------------------------------------------
# Phase E — Task Events API
# ---------------------------------------------------------------------------


async def test_task_events_ordering_and_content(test_settings: Settings) -> None:
    """GET /tasks/{id}/events returns events in ascending sequence order."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            token = await register_and_get_token(client, email="events@deepslate.dev")
            headers = auth_header(token)

            proj = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "Events Project"},
                    headers=headers,
                )
            ).json()["data"]
            task = (
                await client.post(
                    f"/api/v1/projects/{proj['id']}/tasks",
                    json={"requirement": "Task for event history testing."},
                    headers=headers,
                )
            ).json()["data"]
            task_id = task["task_id"]

            # Cancel to create more events
            await client.post(f"/api/v1/tasks/{task_id}/cancel", headers=headers)

            resp = await client.get(
                f"/api/v1/tasks/{task_id}/events", headers=headers
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["success"] is True
            assert body["message"] == "Task events retrieved"
            data = body["data"]
            assert data["task_id"] == task_id
            events = data["events"]
            assert len(events) >= 1

            # Events in ascending sequence order
            seqs = [e["sequence"] for e in events]
            assert seqs == sorted(seqs)
            assert seqs[0] == 1

            # First event is task.created
            assert events[0]["type"] == EventType.TASK_CREATED.value
            assert "event_id" in events[0]
            assert "timestamp" in events[0]
            assert "data" in events[0]

            assert data["last_sequence"] == seqs[-1]


async def test_task_events_after_sequence_filter(test_settings: Settings) -> None:
    """after_sequence parameter filters out earlier events."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            token = await register_and_get_token(client, email="afterseq@deepslate.dev")
            headers = auth_header(token)

            proj = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "AfterSeq Project"},
                    headers=headers,
                )
            ).json()["data"]
            task = (
                await client.post(
                    f"/api/v1/projects/{proj['id']}/tasks",
                    json={"requirement": "Task for after_sequence filter test."},
                    headers=headers,
                )
            ).json()["data"]
            task_id = task["task_id"]

            # Cancel to produce multiple events
            await client.post(f"/api/v1/tasks/{task_id}/cancel", headers=headers)

            # Get all events first
            all_resp = await client.get(
                f"/api/v1/tasks/{task_id}/events", headers=headers
            )
            all_events = all_resp.json()["data"]["events"]
            total = len(all_events)
            assert total >= 2

            # Request after sequence 1 — should return one fewer event
            partial_resp = await client.get(
                f"/api/v1/tasks/{task_id}/events?after_sequence=1", headers=headers
            )
            assert partial_resp.status_code == 200
            partial_events = partial_resp.json()["data"]["events"]
            assert len(partial_events) == total - 1
            # All returned events have sequence > 1
            assert all(e["sequence"] > 1 for e in partial_events)

            # last_sequence is the global max, not just the page max
            assert partial_resp.json()["data"]["last_sequence"] == all_events[-1]["sequence"]


async def test_task_events_limit_validation(test_settings: Settings) -> None:
    """limit > 500 is rejected with 422; limit <= 500 succeeds."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            token = await register_and_get_token(client, email="evlimit@deepslate.dev")
            headers = auth_header(token)

            proj = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "Limit Project"},
                    headers=headers,
                )
            ).json()["data"]
            task = (
                await client.post(
                    f"/api/v1/projects/{proj['id']}/tasks",
                    json={"requirement": "Task for limit validation testing."},
                    headers=headers,
                )
            ).json()["data"]

            bad_resp = await client.get(
                f"/api/v1/tasks/{task['task_id']}/events?limit=501", headers=headers
            )
            assert bad_resp.status_code == 422

            good_resp = await client.get(
                f"/api/v1/tasks/{task['task_id']}/events?limit=500", headers=headers
            )
            assert good_resp.status_code == 200


async def test_task_events_ownership_enforced(test_settings: Settings) -> None:
    """User A cannot access User B's task events."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            token_b = await register_and_get_token(
                client, email="ev-owner-b@deepslate.dev"
            )
            token_a = await register_and_get_token(
                client, email="ev-owner-a@deepslate.dev"
            )
            headers_b = auth_header(token_b)
            headers_a = auth_header(token_a)

            proj = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "B Events Project"},
                    headers=headers_b,
                )
            ).json()["data"]
            task = (
                await client.post(
                    f"/api/v1/projects/{proj['id']}/tasks",
                    json={"requirement": "Task with private event history."},
                    headers=headers_b,
                )
            ).json()["data"]

            resp = await client.get(
                f"/api/v1/tasks/{task['task_id']}/events", headers=headers_a
            )
            assert resp.status_code == 403
            assert resp.json()["error"]["code"] == "FORBIDDEN"


async def test_task_events_nonexistent_task(test_settings: Settings) -> None:
    """GET /tasks/{id}/events for a nonexistent task returns 404."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            token = await register_and_get_token(client, email="ev404@deepslate.dev")
            resp = await client.get(
                "/api/v1/tasks/non-existent-task-id/events",
                headers=auth_header(token),
            )
            assert resp.status_code == 404
            assert resp.json()["error"]["code"] == "NOT_FOUND"
