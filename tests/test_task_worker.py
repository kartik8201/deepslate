"""Unit and integration tests for TaskWorker <-> Orchestrator <-> DB persistence."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import Settings
from backend.database.database import configure_database, close_db, init_db
from backend.database.models import Project, Task, TaskEvent, User
from backend.llm.exceptions import LLMTimeoutError
from backend.llm.gateway import LLMGateway
from backend.llm.router import ModelRouter
from backend.llm.schemas import GenerateRequest, GenerateResponse
from backend.orchestrator import Orchestrator
from backend.schemas.common import TaskStatus
from backend.services.security import hash_password
from backend.services.task_worker import TaskWorker
from backend.tools.filesystem import FilesystemManager
from backend.tools.registry import ToolRegistry
from tests.test_orchestrator import (
    _architecture_output,
    _developer_output,
    _make_response,
    _planner_output,
    _testing_output,
)


async def test_task_worker_processes_queued_task_end_to_end(tmp_path: Path) -> None:
    db_path = tmp_path / "worker.db"
    ws_dir = tmp_path / "workspaces"
    engine, session_maker = configure_database(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    await init_db(engine)

    try:
        async with session_maker() as db:
            user = User(
                email="worker@deepslate.dev",
                password_hash=hash_password("StrongPass123!"),
            )
            db.add(user)
            await db.flush()

            project = Project(
                user_id=user.id,
                name="Worker Project",
                workspace_id="ws-worker-1",
            )
            db.add(project)
            await db.flush()

            task = Task(
                project_id=project.id,
                status=TaskStatus.QUEUED.value,
                requirement="Build math_ops.add(a, b) with pytest.",
            )
            db.add(task)
            await db.commit()
            task_id = task.id

        fs = FilesystemManager(workspaces_dir=ws_dir)
        registry = ToolRegistry(filesystem_manager=fs)
        gateway = LLMGateway(router=ModelRouter(adapters={}), max_retries=1)
        orchestrator = Orchestrator(gateway=gateway, tool_registry=registry)
        worker = TaskWorker(
            orchestrator=orchestrator,
            session_maker=session_maker,
            filesystem_manager=fs,
        )

        # Duplicate enqueue prevention
        assert worker.enqueue(task_id) is True
        assert worker.enqueue(task_id) is False

        responses = [
            _make_response(_planner_output()),
            _make_response(_architecture_output()),
            _make_response(_developer_output()),
            _make_response(_testing_output(overall_assessment="pass")),
        ]

        async def fake_generate(req: GenerateRequest) -> GenerateResponse:
            return responses.pop(0)

        with (
            patch.object(gateway, "generate", side_effect=fake_generate),
            patch("litellm.acompletion", side_effect=AssertionError("Real LLM call!")),
        ):
            await worker.process_task(task_id)

        async with session_maker() as db:
            updated = (await db.execute(select(Task).where(Task.id == task_id))).scalar_one()
            assert updated.status == TaskStatus.COMPLETED.value
            assert updated.checkpoint_data is not None
            assert "planner_output" in updated.checkpoint_data
            assert "TASK-1" in updated.checkpoint_data["developer_outputs"]

            events = (
                await db.execute(
                    select(TaskEvent)
                    .where(TaskEvent.task_id == task_id)
                    .order_by(TaskEvent.sequence)
                )
            ).scalars().all()
            assert len(events) >= 4

        written = fs.read_file("ws-worker-1", "src/math_ops.py")
        assert "def add(a: int, b: int) -> int:" in written["content"]
    finally:
        await close_db()


async def test_task_worker_exception_marks_task_failed(tmp_path: Path) -> None:
    db_path = tmp_path / "worker_err.db"
    engine, session_maker = configure_database(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    await init_db(engine)

    try:
        async with session_maker() as db:
            user = User(
                email="worker-err@deepslate.dev",
                password_hash=hash_password("StrongPass123!"),
            )
            db.add(user)
            await db.flush()
            project = Project(
                user_id=user.id,
                name="Err Project",
                workspace_id="ws-worker-err",
            )
            db.add(project)
            await db.flush()
            task = Task(
                project_id=project.id,
                status=TaskStatus.QUEUED.value,
                requirement="Build something.",
            )
            db.add(task)
            await db.commit()
            task_id = task.id

        gateway = LLMGateway(router=ModelRouter(adapters={}), max_retries=1)
        orchestrator = Orchestrator(gateway=gateway)
        worker = TaskWorker(orchestrator=orchestrator, session_maker=session_maker)

        with patch.object(
            orchestrator,
            "run_task",
            new=AsyncMock(side_effect=RuntimeError("Boom")),
        ):
            await worker.process_task(task_id)

        async with session_maker() as db:
            updated = (await db.execute(select(Task).where(Task.id == task_id))).scalar_one()
            assert updated.status == TaskStatus.FAILED.value
            assert "Boom" in (updated.error_message or "")
    finally:
        await close_db()
