import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.database.connection as db_conn
from backend.api.schemas.project import (
    CreateProjectRequest,
    UpdateProjectRequest,
)
from backend.main import create_app
from backend.services import project_service


@pytest.fixture()
def isolated_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Path]:
    """Point the database module to an isolated temporary SQLite file."""
    db_file = tmp_path / "test_projects.db"
    test_engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    test_session_maker = async_sessionmaker(
        bind=test_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )

    monkeypatch.setattr(db_conn, "engine", test_engine)
    monkeypatch.setattr(db_conn, "AsyncSessionLocal", test_session_maker)
    yield db_file


# --- Unit tests ---


def test_create_project_schema_valid_and_trimmed() -> None:
    """Verify CreateProjectRequest trims whitespace and normalizes blank descriptions."""
    payload = CreateProjectRequest(
        name="  DEEPSLATE Core  ",
        description="  Initial setup  ",
    )
    assert payload.name == "DEEPSLATE Core"
    assert payload.description == "Initial setup"

    payload_blank_desc = CreateProjectRequest(name="Minimal", description="   ")
    assert payload_blank_desc.description is None


@pytest.mark.parametrize("bad_name", ["", "   ", "\t\n"])
def test_create_project_schema_rejects_blank_name(bad_name: str) -> None:
    """Verify CreateProjectRequest rejects empty or whitespace-only names."""
    with pytest.raises(ValidationError):
        CreateProjectRequest(name=bad_name)


def test_create_project_schema_enforces_contract_max_length() -> None:
    """Verify CreateProjectRequest enforces API_CONTRACTS.md max_length=120."""
    valid = CreateProjectRequest(name="x" * 120)
    assert len(valid.name) == 120

    with pytest.raises(ValidationError):
        CreateProjectRequest(name="x" * 121)


def test_update_project_schema_validation() -> None:
    """Verify UpdateProjectRequest validates partial fields properly."""
    partial = UpdateProjectRequest(description="  Updated desc  ")
    assert partial.model_dump(exclude_unset=True) == {"description": "Updated desc"}

    with pytest.raises(ValidationError):
        UpdateProjectRequest(name="   ")

    with pytest.raises(ValidationError):
        UpdateProjectRequest(name=None)


@pytest.mark.asyncio
async def test_project_service_crud(isolated_db: Path) -> None:
    """Verify async service functions create, list, fetch, and update projects."""
    await db_conn.init_db()
    try:
        async with db_conn.AsyncSessionLocal() as session:
            created = await project_service.create_project(
                session,
                CreateProjectRequest(
                    name="Service Test",
                    description="Testing service layer",
                ),
            )
            await session.commit()

        assert uuid.UUID(created.id).version == 4
        assert created.name == "Service Test"
        assert created.description == "Testing service layer"
        assert created.status == "active"
        assert created.created_at is not None
        assert created.updated_at is not None

        async with db_conn.AsyncSessionLocal() as session:
            projects, total = await project_service.list_projects(session)
            fetched = await project_service.get_project_by_id(session, created.id)
            updated = await project_service.update_project(
                session,
                created.id,
                UpdateProjectRequest(name="Service Test v2"),
            )
            await session.commit()
            missing = await project_service.get_project_by_id(session, "does-not-exist")

        assert total == 1
        assert len(projects) == 1
        assert projects[0].id == created.id
        assert fetched is not None
        assert updated is not None
        assert updated.name == "Service Test v2"
        assert updated.description == "Testing service layer"
        assert missing is None
    finally:
        await db_conn.close_db()


# --- Integration tests ---


def test_create_list_get_and_patch_project_endpoints(isolated_db: Path) -> None:
    """Verify /api/v1/projects endpoints conform to API_CONTRACTS.md envelopes."""
    app = create_app()
    with TestClient(app) as client:
        first_resp = client.post(
            "/api/v1/projects",
            json={"name": "Alpha Project", "description": "First workspace"},
        )
        assert first_resp.status_code == 201
        first_body = first_resp.json()
        assert first_body["success"] is True
        assert first_body["message"] == "Project created"
        first = first_body["data"]
        assert uuid.UUID(first["id"]).version == 4
        assert first["name"] == "Alpha Project"
        assert first["description"] == "First workspace"
        assert first["created_at"].endswith("Z")
        assert first["updated_at"].endswith("Z")

        second_resp = client.post(
            "/api/v1/projects",
            json={"name": "Beta Project"},
        )
        assert second_resp.status_code == 201
        second = second_resp.json()["data"]
        assert second["id"] != first["id"]
        assert second["description"] is None

        list_resp = client.get("/api/v1/projects")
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

        paginated_resp = client.get("/api/v1/projects?limit=1&offset=1")
        assert paginated_resp.status_code == 200
        paginated_data = paginated_resp.json()["data"]
        assert paginated_data["total"] == 2
        assert paginated_data["limit"] == 1
        assert paginated_data["offset"] == 1
        assert len(paginated_data["items"]) == 1

        detail_resp = client.get(f"/api/v1/projects/{first['id']}")
        assert detail_resp.status_code == 200
        detail_body = detail_resp.json()
        assert detail_body["success"] is True
        assert detail_body["message"] == "Project retrieved"
        assert detail_body["data"] == first

        patch_resp = client.patch(
            f"/api/v1/projects/{first['id']}",
            json={"name": "Alpha Project v2", "description": "Updated workspace"},
        )
        assert patch_resp.status_code == 200
        patch_body = patch_resp.json()
        assert patch_body["success"] is True
        assert patch_body["message"] == "Project updated"
        assert patch_body["data"]["name"] == "Alpha Project v2"
        assert patch_body["data"]["description"] == "Updated workspace"


def test_project_endpoint_validation_and_not_found(isolated_db: Path) -> None:
    """Verify 422 validation errors and contract 404 error envelope."""
    app = create_app()
    with TestClient(app) as client:
        missing_name = client.post("/api/v1/projects", json={})
        assert missing_name.status_code == 422

        blank_name = client.post("/api/v1/projects", json={"name": "   "})
        assert blank_name.status_code == 422

        too_long_name = client.post("/api/v1/projects", json={"name": "a" * 121})
        assert too_long_name.status_code == 422

        bad_pagination = client.get("/api/v1/projects?offset=-1&limit=101")
        assert bad_pagination.status_code == 422

        not_found = client.get("/api/v1/projects/non-existent-id")
        assert not_found.status_code == 404
        err_body = not_found.json()
        assert err_body["success"] is False
        assert err_body["error"]["code"] == "NOT_FOUND"
        assert err_body["error"]["details"] == {
            "resource": "project",
            "id": "non-existent-id",
        }

        patch_not_found = client.patch(
            "/api/v1/projects/non-existent-id",
            json={"name": "Valid Name"},
        )
        assert patch_not_found.status_code == 404
        assert patch_not_found.json()["error"]["code"] == "NOT_FOUND"


def test_projects_persist_across_app_restart(isolated_db: Path) -> None:
    """Verify created projects persist after shutting down and recreating the app."""
    with TestClient(create_app()) as client_before_restart:
        create_resp = client_before_restart.post(
            "/api/v1/projects",
            json={"name": "Persistent Project", "description": "Survives restart"},
        )
        assert create_resp.status_code == 201
        created_project = create_resp.json()["data"]

    with TestClient(create_app()) as client_after_restart:
        list_resp = client_after_restart.get("/api/v1/projects")
        assert list_resp.status_code == 200
        data = list_resp.json()["data"]
        assert data["total"] == 1
        assert data["items"][0]["id"] == created_project["id"]

        detail_resp = client_after_restart.get(
            f"/api/v1/projects/{created_project['id']}"
        )
        assert detail_resp.status_code == 200
        assert detail_resp.json()["data"]["name"] == "Persistent Project"
        assert detail_resp.json()["data"]["description"] == "Survives restart"
