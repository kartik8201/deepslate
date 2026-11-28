"""Unit and integration tests for the DEEPSLATE Project Management module."""

import uuid
from datetime import datetime

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import get_current_user_id
from backend.config import Settings
from backend.database.models import User, new_uuid
from backend.main import create_app
from backend.schemas.project import CreateProjectRequest, UpdateProjectRequest
from backend.services import project_service
from tests.conftest import auth_header, register_and_get_token


# --- Unit tests ---


def test_create_project_schema_validation() -> None:
    """Verify CreateProjectRequest enforces length limits from API_CONTRACTS.md."""
    payload = CreateProjectRequest(name="DEEPSLATE Core", description="Initial setup")
    assert payload.name == "DEEPSLATE Core"
    assert payload.description == "Initial setup"

    valid_max = CreateProjectRequest(name="x" * 120)
    assert len(valid_max.name) == 120

    with pytest.raises(ValidationError):
        CreateProjectRequest(name="")

    with pytest.raises(ValidationError):
        CreateProjectRequest(name="x" * 121)


def test_update_project_schema_validation() -> None:
    """Verify UpdateProjectRequest validates partial fields properly."""
    partial = UpdateProjectRequest(description="Updated desc")
    assert partial.model_dump(exclude_unset=True) == {"description": "Updated desc"}

    with pytest.raises(ValidationError):
        UpdateProjectRequest(name="")


async def test_project_service_crud(
    db_session: AsyncSession, test_settings: Settings
) -> None:
    """Verify async service functions create, list, fetch, and update projects."""
    user = User(
        id=new_uuid(),
        email="aman@deepslate.dev",
        password_hash="hashed-password-placeholder",
    )
    db_session.add(user)
    await db_session.commit()

    created = await project_service.create_project(
        db_session,
        CreateProjectRequest(name="  Service Test  ", description="  Testing service layer  "),
        user_id=user.id,
        workspaces_dir=test_settings.workspaces_dir,
    )

    assert uuid.UUID(created.id).version == 4
    assert created.user_id == user.id
    assert created.name == "Service Test"
    assert created.description == "Testing service layer"
    assert uuid.UUID(created.workspace_id).version == 4
    assert (test_settings.workspaces_dir / created.workspace_id).is_dir()
    assert created.created_at is not None

    projects, total = await project_service.list_projects(db_session, user_id=user.id)
    assert total == 1
    assert len(projects) == 1
    assert projects[0].id == created.id

    fetched = await project_service.get_project_by_id(db_session, created.id)
    assert fetched is not None
    assert fetched.id == created.id

    updated = await project_service.update_project(
        db_session,
        fetched,
        UpdateProjectRequest(name="  Service Test v2  "),
    )
    assert updated.name == "Service Test v2"
    assert updated.description == "Testing service layer"

    missing = await project_service.get_project_by_id(db_session, "does-not-exist")
    assert missing is None


# --- Integration tests ---


async def test_create_list_get_and_patch_project_endpoints(
    test_settings: Settings,
) -> None:
    """Verify /api/v1/projects endpoints conform to API_CONTRACTS.md envelopes."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            token = await register_and_get_token(client)
            headers = auth_header(token)

            first_resp = await client.post(
                "/api/v1/projects",
                json={"name": "Alpha Project", "description": "First workspace"},
                headers=headers,
            )
            assert first_resp.status_code == 201
            first_body = first_resp.json()
            assert first_body["success"] is True
            assert first_body["message"] == "Project created"
            first = first_body["data"]
            assert uuid.UUID(first["id"]).version == 4
            assert uuid.UUID(first["user_id"]).version == 4
            assert uuid.UUID(first["workspace_id"]).version == 4
            assert first["name"] == "Alpha Project"
            assert first["description"] == "First workspace"
            assert datetime.fromisoformat(first["created_at"]) is not None
            assert (test_settings.workspaces_dir / first["workspace_id"]).is_dir()

            second_resp = await client.post(
                "/api/v1/projects",
                json={"name": "Beta Project"},
                headers=headers,
            )
            assert second_resp.status_code == 201
            second = second_resp.json()["data"]
            assert second["id"] != first["id"]
            assert second["workspace_id"] != first["workspace_id"]
            assert second["description"] is None

            list_resp = await client.get("/api/v1/projects", headers=headers)
            assert list_resp.status_code == 200
            list_body = list_resp.json()
            assert list_body["success"] is True
            assert list_body["message"] == "Projects retrieved"
            data = list_body["data"]
            assert data["total"] == 2
            assert data["limit"] == 20
            assert data["offset"] == 0
            assert len(data["items"]) == 2
            assert {item["id"] for item in data["items"]} == {first["id"], second["id"]}

            paginated_resp = await client.get(
                "/api/v1/projects?limit=1&offset=1", headers=headers
            )
            assert paginated_resp.status_code == 200
            paginated_data = paginated_resp.json()["data"]
            assert paginated_data["total"] == 2
            assert paginated_data["limit"] == 1
            assert paginated_data["offset"] == 1
            assert len(paginated_data["items"]) == 1

            detail_resp = await client.get(
                f"/api/v1/projects/{first['id']}", headers=headers
            )
            assert detail_resp.status_code == 200
            detail_body = detail_resp.json()
            assert detail_body["success"] is True
            assert detail_body["message"] == "Project retrieved"
            assert detail_body["data"] == first

            patch_resp = await client.patch(
                f"/api/v1/projects/{first['id']}",
                json={"name": "Alpha Project v2", "description": "Updated workspace"},
                headers=headers,
            )
            assert patch_resp.status_code == 200
            patch_body = patch_resp.json()
            assert patch_body["success"] is True
            assert patch_body["message"] == "Project updated"
            assert patch_body["data"]["name"] == "Alpha Project v2"
            assert patch_body["data"]["description"] == "Updated workspace"


async def test_project_endpoint_validation_and_not_found(
    test_settings: Settings,
) -> None:
    """Verify 422 validation errors and contract 404 error envelope."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            token = await register_and_get_token(client, email="val@deepslate.dev")
            headers = auth_header(token)

            missing_name = await client.post(
                "/api/v1/projects", json={}, headers=headers
            )
            assert missing_name.status_code == 422
            assert missing_name.json()["error"]["code"] == "VALIDATION_ERROR"

            blank_name = await client.post(
                "/api/v1/projects", json={"name": "   "}, headers=headers
            )
            assert blank_name.status_code == 422
            assert blank_name.json()["error"]["code"] == "VALIDATION_ERROR"

            too_long_name = await client.post(
                "/api/v1/projects", json={"name": "a" * 121}, headers=headers
            )
            assert too_long_name.status_code == 422

            bad_pagination = await client.get(
                "/api/v1/projects?offset=-1&limit=101", headers=headers
            )
            assert bad_pagination.status_code == 422

            not_found = await client.get(
                "/api/v1/projects/non-existent-id", headers=headers
            )
            assert not_found.status_code == 404
            err_body = not_found.json()
            assert err_body["success"] is False
            assert err_body["error"]["code"] == "NOT_FOUND"
            assert err_body["error"]["details"] == {
                "resource": "project",
                "id": "non-existent-id",
            }

            patch_not_found = await client.patch(
                "/api/v1/projects/non-existent-id",
                json={"name": "Valid Name"},
                headers=headers,
            )
            assert patch_not_found.status_code == 404
            assert patch_not_found.json()["error"]["code"] == "NOT_FOUND"


async def test_projects_persist_across_app_restart(test_settings: Settings) -> None:
    """Verify created projects persist after shutting down and recreating the app."""
    app_before = create_app(test_settings)
    created_project = None
    async with app_before.router.lifespan_context(app_before):
        transport = ASGITransport(app=app_before)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            token = await register_and_get_token(client, email="restart@deepslate.dev")
            headers = auth_header(token)
            create_resp = await client.post(
                "/api/v1/projects",
                json={"name": "Persistent Project", "description": "Survives restart"},
                headers=headers,
            )
            assert create_resp.status_code == 201
            created_project = create_resp.json()["data"]

    app_after = create_app(test_settings)
    async with app_after.router.lifespan_context(app_after):
        transport = ASGITransport(app=app_after)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Login to get a new token (same user, same DB)
            login_resp = await client.post(
                "/api/v1/auth/login",
                json={"email": "restart@deepslate.dev", "password": "TestPassword123!"},
            )
            assert login_resp.status_code == 200
            token2 = login_resp.json()["data"]["access_token"]
            headers2 = auth_header(token2)

            list_resp = await client.get("/api/v1/projects", headers=headers2)
            assert list_resp.status_code == 200
            data = list_resp.json()["data"]
            assert data["total"] == 1
            assert data["items"][0]["id"] == created_project["id"]

            detail_resp = await client.get(
                f"/api/v1/projects/{created_project['id']}", headers=headers2
            )
            assert detail_resp.status_code == 200
            assert detail_resp.json()["data"]["name"] == "Persistent Project"
            assert detail_resp.json()["data"]["description"] == "Survives restart"


async def test_docs_endpoint_available(test_settings: Settings) -> None:
    """Verify GET /docs is served by FastAPI."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            docs_resp = await client.get("/docs")
            assert docs_resp.status_code == 200


async def test_project_service_delete_and_workspace_isolation(
    db_session: AsyncSession, test_settings: Settings
) -> None:
    """Verify delete_project removes only the target project and its workspace."""
    user = User(
        id=new_uuid(),
        email="owner@deepslate.dev",
        password_hash="hashed-password-placeholder",
    )
    db_session.add(user)
    await db_session.commit()

    proj_a = await project_service.create_project(
        db_session,
        CreateProjectRequest(name="Project A"),
        user_id=user.id,
        workspaces_dir=test_settings.workspaces_dir,
    )
    proj_b = await project_service.create_project(
        db_session,
        CreateProjectRequest(name="Project B"),
        user_id=user.id,
        workspaces_dir=test_settings.workspaces_dir,
    )

    ws_a = test_settings.workspaces_dir / proj_a.workspace_id
    ws_b = test_settings.workspaces_dir / proj_b.workspace_id
    (ws_a / "a.txt").write_text("alpha", encoding="utf-8")
    (ws_b / "b.txt").write_text("beta", encoding="utf-8")

    deleted_id = await project_service.delete_project(
        db_session, proj_a, workspaces_dir=test_settings.workspaces_dir
    )
    assert deleted_id == proj_a.id
    assert await project_service.get_project_by_id(db_session, proj_a.id) is None
    assert not ws_a.exists()

    # Sibling project and its files must remain untouched
    assert await project_service.get_project_by_id(db_session, proj_b.id) is not None
    assert ws_b.is_dir()
    assert (ws_b / "b.txt").read_text(encoding="utf-8") == "beta"

    for bad_ws in ("", ".", "..", "../escape", "nested/path"):
        with pytest.raises(ValueError):
            project_service._delete_workspace_dir(test_settings.workspaces_dir, bad_ws)


async def test_delete_project_endpoint_and_isolation(
    test_settings: Settings,
) -> None:
    """Verify DELETE /api/v1/projects/{id} contract, 404 handling, and isolation."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            token = await register_and_get_token(client, email="del@deepslate.dev")
            headers = auth_header(token)

            p1 = (
                await client.post(
                    "/api/v1/projects", json={"name": "Delete Me"}, headers=headers
                )
            ).json()["data"]
            p2 = (
                await client.post(
                    "/api/v1/projects", json={"name": "Keep Me"}, headers=headers
                )
            ).json()["data"]

            ws1 = test_settings.workspaces_dir / p1["workspace_id"]
            ws2 = test_settings.workspaces_dir / p2["workspace_id"]
            (ws1 / "temp.py").write_text("print(1)", encoding="utf-8")
            (ws2 / "keep.py").write_text("print(2)", encoding="utf-8")

            del_resp = await client.delete(
                f"/api/v1/projects/{p1['id']}", headers=headers
            )
            assert del_resp.status_code == 200
            assert del_resp.json() == {
                "success": True,
                "data": {"deleted_project_id": p1["id"]},
                "message": "Project and workspace deleted",
            }
            assert not ws1.exists()

            # Deleted project returns 404 on subsequent GET and DELETE
            get_deleted = await client.get(
                f"/api/v1/projects/{p1['id']}", headers=headers
            )
            assert get_deleted.status_code == 404
            assert get_deleted.json()["error"]["code"] == "NOT_FOUND"

            del_again = await client.delete(
                f"/api/v1/projects/{p1['id']}", headers=headers
            )
            assert del_again.status_code == 404
            assert del_again.json()["error"]["code"] == "NOT_FOUND"

            del_missing = await client.delete(
                "/api/v1/projects/non-existent-id", headers=headers
            )
            assert del_missing.status_code == 404
            assert del_missing.json()["error"]["code"] == "NOT_FOUND"

            # Second project and workspace remain intact
            get_kept = await client.get(f"/api/v1/projects/{p2['id']}", headers=headers)
            assert get_kept.status_code == 200
            assert (ws2 / "keep.py").read_text(encoding="utf-8") == "print(2)"


async def test_delete_project_enforces_ownership(test_settings: Settings) -> None:
    """Verify a user cannot delete a project owned by another user."""
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Register owner and create a project
            owner_token = await register_and_get_token(
                client, email="owner2@deepslate.dev"
            )
            owner_headers = auth_header(owner_token)
            created = (
                await client.post(
                    "/api/v1/projects",
                    json={"name": "Owned Project"},
                    headers=owner_headers,
                )
            ).json()["data"]
            ws_dir = test_settings.workspaces_dir / created["workspace_id"]
            assert ws_dir.is_dir()

            # Register a different user and try to delete
            other_token = await register_and_get_token(
                client, email="other@deepslate.dev"
            )
            other_headers = auth_header(other_token)
            forbidden_resp = await client.delete(
                f"/api/v1/projects/{created['id']}", headers=other_headers
            )
            assert forbidden_resp.status_code == 403
            assert forbidden_resp.json()["error"]["code"] == "FORBIDDEN"

            # Project and workspace must still exist for the real owner
            owner_get = await client.get(
                f"/api/v1/projects/{created['id']}", headers=owner_headers
            )
            assert owner_get.status_code == 200
            assert ws_dir.is_dir()
