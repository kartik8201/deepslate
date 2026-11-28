"""Pytest configuration and shared fixtures for Phase 1 backend tests."""

import os
from collections.abc import AsyncGenerator, Iterator
from pathlib import Path
import shutil
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

# Ensure required env var exists before importing backend.main during test discovery
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-deepslate-phase-1-only")

from backend.config import Settings
from backend.database.database import (
    close_db,
    configure_database,
    init_db,
)


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    """Provide isolated test settings using a temporary SQLite DB and workspace dir."""
    db_path = tmp_path / "test_deepslate.db"
    workspaces_dir = tmp_path / "workspaces"
    return Settings(
        app_env="test",
        database_url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
        jwt_secret_key="test-secret-key-for-deepslate-phase-1-only",
        cors_origins="http://localhost:5173",
        workspaces_dir=workspaces_dir,
    )


@pytest.fixture
async def db_session(test_settings: Settings) -> AsyncGenerator[AsyncSession, None]:
    """Initialize a fresh temporary SQLite database and yield an AsyncSession."""
    engine, session_maker = configure_database(test_settings.database_url)
    await init_db(engine)
    try:
        async with session_maker() as session:
            yield session
    finally:
        await close_db()


async def register_and_get_token(
    client: AsyncClient,
    email: str = "test@deepslate.dev",
    password: str = "TestPassword123!",
) -> str:
    """Register a user and return the Bearer token for use in Authorization headers."""
    resp = await client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password},
    )
    assert resp.status_code == 201, f"Registration failed: {resp.text}"
    return resp.json()["data"]["access_token"]


def auth_header(token: str) -> dict[str, str]:
    """Return an Authorization header dict for the given token."""
    return {"Authorization": f"Bearer {token}"}


REPO_ROOT = Path(__file__).resolve().parent.parent
DOCKER_MOUNT_TEST_ROOT = REPO_ROOT / ".docker-mount-test"


@pytest.fixture
def docker_bind_workspaces_dir() -> Iterator[Path]:
    """Provide a unique, repository-local workspaces directory for Docker bind mounts.

    Uses ``<repo>/.docker-mount-test/run-<uuid>/workspaces`` instead of
    Windows ``%TEMP%`` so Docker Desktop (WSL 2) can bind-mount project
    workspaces reliably without host temp-folder permission errors.
    """
    DOCKER_MOUNT_TEST_ROOT.mkdir(parents=True, exist_ok=True)
    run_dir = DOCKER_MOUNT_TEST_ROOT / f"run-{uuid4().hex}"
    workspaces_dir = run_dir / "workspaces"
    workspaces_dir.mkdir(parents=True, exist_ok=True)
    try:
        yield workspaces_dir
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)
        try:
            if DOCKER_MOUNT_TEST_ROOT.exists() and not any(DOCKER_MOUNT_TEST_ROOT.iterdir()):
                DOCKER_MOUNT_TEST_ROOT.rmdir()
        except OSError:
            pass
