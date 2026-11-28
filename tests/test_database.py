"""Database initialization, foreign key enforcement, Alembic migration, and config tests."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import Settings
from backend.database.models import Project

EXPECTED_TABLES = {
    "users",
    "projects",
    "tasks",
    "agent_runs",
    "messages",
    "task_events",
    "tool_calls",
    "approvals",
    "artifacts",
}


async def test_init_db_creates_all_nine_tables(db_session: AsyncSession) -> None:
    """All nine contracted tables should be created by init_db()."""
    result = await db_session.execute(
        text("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    )
    table_names = {row[0] for row in result.fetchall()}
    assert table_names == EXPECTED_TABLES


async def test_sqlite_foreign_keys_pragma_enabled(db_session: AsyncSession) -> None:
    """PRAGMA foreign_keys must be enabled and reject orphan records."""
    pragma_result = await db_session.execute(text("PRAGMA foreign_keys"))
    assert pragma_result.scalar() == 1

    orphan_project = Project(
        user_id="00000000-0000-4000-8000-000000000999",
        name="Orphan Project",
    )
    db_session.add(orphan_project)
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


def test_alembic_upgrade_and_downgrade(tmp_path: Path) -> None:
    """Alembic migrations should cleanly create and drop all nine tables."""
    db_file = tmp_path / "alembic_test.db"
    sync_url = f"sqlite:///{db_file.as_posix()}"

    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", sync_url)

    command.upgrade(alembic_cfg, "head")

    engine = create_engine(sync_url)
    try:
        inspector = inspect(engine)
        migrated_tables = set(inspector.get_table_names()) - {"alembic_version"}
        assert migrated_tables == EXPECTED_TABLES

        task_event_indexes = {idx["name"] for idx in inspector.get_indexes("task_events")}
        assert "ix_task_events_task_seq" in task_event_indexes

        task_event_uniques = {uc["name"] for uc in inspector.get_unique_constraints("task_events")}
        assert "uq_task_events_task_sequence" in task_event_uniques
    finally:
        engine.dispose()

    command.downgrade(alembic_cfg, "base")

    engine_after = create_engine(sync_url)
    try:
        inspector_after = inspect(engine_after)
        remaining_tables = set(inspector_after.get_table_names()) - {"alembic_version"}
        assert remaining_tables == set()
    finally:
        engine_after.dispose()


def test_settings_validation_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings must require JWT_SECRET_KEY >= 32 chars and disallow wildcard CORS."""
    monkeypatch.delenv("JWT_SECRET_KEY", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            jwt_secret_key="a" * 32,
            cors_origins="*",
        )

    valid = Settings(
        _env_file=None,  # type: ignore[call-arg]
        jwt_secret_key="a" * 32,
        cors_origins="http://localhost:5173, http://127.0.0.1:5173",
    )
    assert valid.cors_origin_list == ["http://localhost:5173", "http://127.0.0.1:5173"]
