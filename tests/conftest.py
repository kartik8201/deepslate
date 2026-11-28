"""Pytest configuration and shared fixtures for Phase 1 backend tests."""

import os
from collections.abc import AsyncGenerator
from pathlib import Path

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
