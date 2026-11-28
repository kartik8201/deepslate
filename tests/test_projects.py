import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.database.connection as db_conn
from backend.api.schemas.project import ProjectCreate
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


def test_project_create_schema_valid_and_trimmed() -> None:
    """Verify ProjectCreate trims whitespace and normalizes blank descriptions."""
    payload = ProjectCreate(name="  DEEPSLATE Core  ", description="  Initial setup  ")
    assert payload.name == "DEEPSLATE Core"
    assert payload.description == "Initial setup"

    payload_blank_desc = ProjectCreate(name="Minimal", description="   ")
    assert payload_blank_desc.description is None


@pytest.mark.parametrize("bad_name", ["", "   ", "\t\n"])
def test_project_create_schema_rejects_blank_name(bad_name: str) -> None:
    """Verify ProjectCreate rejects empty or whitespace-only names."""
    with pytest.raises(ValidationError):
        ProjectCreate(name=bad_name)


def test_project_create_schema_rejects_overlong_name() -> None:
    """Verify ProjectCreate enforces max length on project name."""
    with pytest.raises(ValidationError):
        ProjectCreate(name="x" * 201)


@pytest.mark.asyncio
async def test_project_service_crud(isolated_db: Path) -> None:
    """Verify async service functions create, list, and fetch projects."""
    await db_conn.init_db()
    try:
        async with db_conn.AsyncSessionLocal() as session:
            created = await project_service.create_project(
                session,
                ProjectCreate(name="Service Test", description="Testing service layer"),
            )
            await session.commit()

        assert uuid.UUID(created.id).version == 4
        assert created.name == "Service Test"
        assert created.description == "Testing service layer"
        assert created.status == "active"
        assert created.created_at is not None
        assert created.updated_at is not None

        async with db_conn.AsyncSessionLocal() as session:
            projects = await project_service.list_projects(session)
            fetched = await project_service.get_project_by_id(session, created.id)
            missing = await project_service.get_project_by_id(session, "does-not-exist")

        assert len(projects) == 1
        assert projects[0].id == created.id
        assert fetched is not None
        assert fetched.name == "Service Test"
        assert missing is None
    finally:
        await db_conn.close_db()


# --- Integration tests ---


def test_create_list_and_get_project_endpoints(isolated_db: Path) -> None:
    """Verify POST /api/projects, GET /api/projects, and GET /api/projects/{id}."""
    app = create_app()
    with TestClient(app) as client:
        first_resp = client.post(
            "/api/projects",
            json={"name": "Alpha Project", "description": "First workspace"},
        )
        assert first_resp.status_code == 201
        first = first_resp.json()
        assert uuid.UUID(first["id"]).version == 4
        assert first["name"] == "Alpha Project"
        assert first["description"] == "First workspace"
        assert first["status"] == "active"
        assert "created_at" in first
        assert "updated_at" in first

        second_resp = client.post(
            "/api/projects",
            json={"name": "Beta Project"},
        )
        assert second_resp.status_code == 201
        second = second_resp.json()
        assert second["id"] != first["id"]
        assert second["description"] is None

        list_resp = client.get("/api/projects")
        assert list_resp.status_code == 200
        items = list_resp.json()
        assert len(items) == 2
        assert {item["id"] for item in items} == {first["id"], second["id"]}

        paginated_resp = client.get("/api/projects?skip=0&limit=1")
        assert paginated_resp.status_code == 200
        assert len(paginated_resp.json()) == 1

        detail_resp = client.get(f"/api/projects/{first['id']}")
        assert detail_resp.status_code == 200
        assert detail_resp.json() == first


def test_project_endpoint_validation_and_not_found(isolated_db: Path) -> None:
    """Verify 422 validation errors and 404 handling on project endpoints."""
    app = create_app()
    with TestClient(app) as client:
        missing_name = client.post("/api/projects", json={})
        assert missing_name.status_code == 422

        blank_name = client.post("/api/projects", json={"name": "   "})
        assert blank_name.status_code == 422

        bad_pagination = client.get("/api/projects?skip=-1&limit=0")
        assert bad_pagination.status_code == 422

        not_found = client.get("/api/projects/non-existent-id")
        assert not_found.status_code == 404
        assert "not found" in not_found.json()["detail"].lower()


def test_projects_persist_across_app_restart(isolated_db: Path) -> None:
    """Verify created projects persist after shutting down and recreating the app."""
    with TestClient(create_app()) as client_before_restart:
        create_resp = client_before_restart.post(
            "/api/projects",
            json={"name": "Persistent Project", "description": "Survives restart"},
        )
        assert create_resp.status_code == 201
        created_project = create_resp.json()

    # Start a brand-new FastAPI app instance against the same SQLite database file.
    with TestClient(create_app()) as client_after_restart:
        list_resp = client_after_restart.get("/api/projects")
        assert list_resp.status_code == 200
        projects = list_resp.json()
        assert len(projects) == 1
        assert projects[0]["id"] == created_project["id"]

        detail_resp = client_after_restart.get(
            f"/api/projects/{created_project['id']}"
        )
        assert detail_resp.status_code == 200
        assert detail_resp.json()["name"] == "Persistent Project"
        assert detail_resp.json()["description"] == "Survives restart"
