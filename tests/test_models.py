"""ORM model, relationship, constraint, cascade, password hashing, and schema tests."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.database.models import (
    AgentRun,
    Approval,
    Artifact,
    Message,
    Project,
    Task,
    TaskEvent,
    ToolCall,
    User,
)
from backend.schemas import (
    AgentRunResponse,
    ApprovalRequestResponse,
    ArtifactResponse,
    MessageResponse,
    ProjectResponse,
    TaskEventEnvelope,
    TaskResponse,
    ToolCallResponse,
    UserResponse,
)
from backend.services.security import hash_password, verify_password


def test_password_hashing_and_verification() -> None:
    """Password hashing must use bcrypt and never store plaintext."""
    raw = "StrongPassword123!"
    hashed = hash_password(raw)

    assert hashed != raw
    assert hashed.startswith("$2")
    assert verify_password(raw, hashed) is True
    assert verify_password("WrongPassword!", hashed) is False
    assert verify_password("", hashed) is False

    with pytest.raises(ValueError):
        hash_password("")


async def test_all_nine_models_relationships_and_schemas(db_session: AsyncSession) -> None:
    """Create all 9 entities, verify relationships, and validate Pydantic v2 schemas."""
    user = User(
        email="kartik@deepslate.dev",
        password_hash=hash_password("StrongPassword123!"),
    )
    db_session.add(user)
    await db_session.flush()

    project = Project(
        user_id=user.id,
        name="Todo REST API",
        description="FastAPI service with pytest suite",
    )
    db_session.add(project)
    await db_session.flush()

    task = Task(
        project_id=project.id,
        status="AWAITING_APPROVAL",
        requirement="Build a Python FastAPI todo service with SQLite persistence.",
        model_preference="gemini/gemini-2.5-pro",
        checkpoint_data={"last_completed_stage": "ARCHITECTING"},
    )
    db_session.add(task)
    await db_session.flush()

    agent_run = AgentRun(
        task_id=task.id,
        agent_name="developer",
        status="RUNNING",
        model_used="groq/llama-3.3-70b-versatile",
        input={"step": 1},
    )
    db_session.add(agent_run)
    await db_session.flush()

    message = Message(
        agent_run_id=agent_run.id,
        role="assistant",
        content="Proposing file cleanup.",
        token_count=42,
    )
    event = TaskEvent(
        task_id=task.id,
        sequence=1,
        event_type="approval.requested",
        payload={"summary": "Delete legacy handler"},
    )
    tool_call = ToolCall(
        task_id=task.id,
        agent_run_id=agent_run.id,
        tool_name="delete_file",
        arguments={"path": "src/old_handler.py"},
        reason="Remove obsolete code",
        status="awaiting_approval",
    )
    db_session.add_all([message, event, tool_call])
    await db_session.flush()

    approval = Approval(
        task_id=task.id,
        agent_run_id=agent_run.id,
        tool_call_id=tool_call.id,
        action_type="destructive_file_op",
        summary="Delete legacy source file src/old_handler.py",
        arguments={"path": "src/old_handler.py"},
        status="PENDING",
    )
    artifact = Artifact(
        task_id=task.id,
        file_path="src/main.py",
        artifact_type="source_file",
        size_bytes=512,
    )
    db_session.add_all([approval, artifact])
    await db_session.commit()

    # Reload full graph via relationships
    loaded_user = (
        await db_session.execute(
            select(User)
            .where(User.id == user.id)
            .options(
                selectinload(User.projects)
                .selectinload(Project.tasks)
                .selectinload(Task.agent_runs)
                .selectinload(AgentRun.messages),
                selectinload(User.projects)
                .selectinload(Project.tasks)
                .selectinload(Task.events),
                selectinload(User.projects)
                .selectinload(Project.tasks)
                .selectinload(Task.tool_calls)
                .selectinload(ToolCall.approval),
                selectinload(User.projects)
                .selectinload(Project.tasks)
                .selectinload(Task.approvals),
                selectinload(User.projects)
                .selectinload(Project.tasks)
                .selectinload(Task.artifacts),
            )
        )
    ).scalar_one()

    assert len(loaded_user.projects) == 1
    loaded_project = loaded_user.projects[0]
    assert len(loaded_project.tasks) == 1
    loaded_task = loaded_project.tasks[0]
    assert len(loaded_task.agent_runs) == 1
    assert len(loaded_task.events) == 1
    assert len(loaded_task.tool_calls) == 1
    assert len(loaded_task.approvals) == 1
    assert len(loaded_task.artifacts) == 1
    assert loaded_task.agent_runs[0].messages[0].content == "Proposing file cleanup."
    assert loaded_task.tool_calls[0].approval is not None
    assert loaded_task.tool_calls[0].approval.id == approval.id

    # Validate Pydantic v2 schemas directly from ORM instances
    assert str(UserResponse.model_validate(loaded_user).id) == user.id
    assert str(ProjectResponse.model_validate(loaded_project).id) == project.id
    assert str(TaskResponse.model_validate(loaded_task).task_id) == task.id
    assert str(AgentRunResponse.model_validate(loaded_task.agent_runs[0]).id) == agent_run.id
    assert str(MessageResponse.model_validate(loaded_task.agent_runs[0].messages[0]).id) == message.id
    assert str(TaskEventEnvelope.model_validate(loaded_task.events[0]).event_id) == event.id
    assert str(ToolCallResponse.model_validate(loaded_task.tool_calls[0]).id) == tool_call.id
    assert str(ApprovalRequestResponse.model_validate(loaded_task.approvals[0]).id) == approval.id
    assert str(ArtifactResponse.model_validate(loaded_task.artifacts[0]).id) == artifact.id


async def test_unique_constraints_enforced(db_session: AsyncSession) -> None:
    """Unique constraints on email, workspace_id, task_events sequence, and approval tool_call_id must hold."""
    u1 = User(email="dup@deepslate.dev", password_hash=hash_password("SecretPass123!"))
    db_session.add(u1)
    await db_session.commit()
    u1_id = u1.id

    u2 = User(email="dup@deepslate.dev", password_hash=hash_password("SecretPass123!"))
    db_session.add(u2)
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    p1 = Project(user_id=u1_id, name="P1", workspace_id="shared-ws")
    db_session.add(p1)
    await db_session.commit()
    p1_id = p1.id

    p2 = Project(user_id=u1_id, name="P2", workspace_id="shared-ws")
    db_session.add(p2)
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    t = Task(project_id=p1_id, requirement="Build a test task for constraint validation.")
    db_session.add(t)
    await db_session.flush()
    t_id = t.id

    e1 = TaskEvent(task_id=t_id, sequence=1, event_type="task.created", payload={})
    e2 = TaskEvent(task_id=t_id, sequence=1, event_type="task.status_changed", payload={})
    db_session.add_all([e1, e2])
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    # Re-create task + run + tool_call to verify unique approval per tool_call_id
    t2 = Task(project_id=p1_id, requirement="Verify unique approval per tool call.")
    db_session.add(t2)
    await db_session.flush()
    run = AgentRun(task_id=t2.id, agent_name="developer", status="RUNNING", input={})
    db_session.add(run)
    await db_session.flush()
    tc = ToolCall(
        task_id=t2.id,
        agent_run_id=run.id,
        tool_name="delete_file",
        arguments={"path": "src/x.py"},
        reason="Cleanup",
        status="awaiting_approval",
    )
    db_session.add(tc)
    await db_session.flush()
    a1 = Approval(
        task_id=t2.id,
        agent_run_id=run.id,
        tool_call_id=tc.id,
        action_type="destructive_file_op",
        summary="Delete x.py",
        arguments={"path": "src/x.py"},
    )
    a2 = Approval(
        task_id=t2.id,
        agent_run_id=run.id,
        tool_call_id=tc.id,
        action_type="destructive_file_op",
        summary="Duplicate approval",
        arguments={"path": "src/x.py"},
    )
    db_session.add_all([a1, a2])
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_cascade_delete_removes_dependent_records(db_session: AsyncSession) -> None:
    """Deleting a user must cascade delete projects, tasks, and all child entities."""
    user = User(email="cascade@deepslate.dev", password_hash=hash_password("CascadePass123!"))
    db_session.add(user)
    await db_session.flush()

    project = Project(user_id=user.id, name="Cascade Project")
    db_session.add(project)
    await db_session.flush()

    task = Task(project_id=project.id, requirement="Verify cascading deletes across all tables.")
    db_session.add(task)
    await db_session.flush()

    run = AgentRun(task_id=task.id, agent_name="planner", status="COMPLETED", input={})
    db_session.add(run)
    await db_session.flush()

    tool_call = ToolCall(
        task_id=task.id,
        agent_run_id=run.id,
        tool_name="delete_file",
        arguments={"path": "src/a.py"},
        reason="Cleanup",
        status="awaiting_approval",
    )
    msg = Message(agent_run_id=run.id, role="user", content="hello")
    ev = TaskEvent(task_id=task.id, sequence=1, event_type="task.created", payload={})
    art = Artifact(
        task_id=task.id,
        file_path="src/a.py",
        artifact_type="source_file",
        size_bytes=10,
        created_at=datetime.now(UTC),
    )
    db_session.add_all([tool_call, msg, ev, art])
    await db_session.flush()

    approval = Approval(
        task_id=task.id,
        agent_run_id=run.id,
        tool_call_id=tool_call.id,
        action_type="destructive_file_op",
        summary="Delete file",
        arguments={"path": "src/a.py"},
    )
    db_session.add(approval)
    await db_session.commit()

    await db_session.delete(user)
    await db_session.commit()

    for model in (Project, Task, AgentRun, Message, TaskEvent, ToolCall, Approval, Artifact):
        rows = (await db_session.execute(select(model))).scalars().all()
        assert rows == []
