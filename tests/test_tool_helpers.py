"""Unit tests for Tool Registry helpers: recursive secret redaction, audit logger, and permissions."""

from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database.models import AgentRun, Project, Task, ToolCall, User
from backend.schemas.common import AgentName, TaskStatus, ToolName, ToolStatus
from backend.services.security import hash_password
from backend.tools import (
    DEFAULT_AGENT_TOOL_MATRIX,
    PermissionLevel,
    PermissionPolicy,
    REDACTED_PLACEHOLDER,
    ToolAuditLogger,
    ToolRequest,
    redact_secrets,
    redact_string,
)


def test_redact_secrets_nested_structures() -> None:
    payload = {
        "password": "my-secret-password",
        "database_url": "postgresql://user:pass@localhost/db",
        "nested": {
            "auth_token": "tok_12345",
            "safe": "hello",
            "items": [
                {"client_secret": "shh"},
                "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
                "DATABASE_URL=sqlite:///prod.db",
            ],
        },
    }
    redacted = redact_secrets(payload)
    assert redacted["password"] == REDACTED_PLACEHOLDER
    assert redacted["database_url"] == REDACTED_PLACEHOLDER
    assert redacted["nested"]["auth_token"] == REDACTED_PLACEHOLDER
    assert redacted["nested"]["safe"] == "hello"
    assert redacted["nested"]["items"][0]["client_secret"] == REDACTED_PLACEHOLDER
    assert redacted["nested"]["items"][1] == f"Bearer {REDACTED_PLACEHOLDER}"
    assert redacted["nested"]["items"][2] == f"DATABASE_URL={REDACTED_PLACEHOLDER}"


def test_redact_string_inline_patterns() -> None:
    raw = "Error using sk-1234567890abcdef and gsk_abcdef1234567890"
    redacted = redact_string(raw)
    assert "sk-1234567890abcdef" not in redacted
    assert "gsk_abcdef1234567890" not in redacted
    assert REDACTED_PLACEHOLDER in redacted


def test_tool_request_rejects_agent_supplied_approved_boolean() -> None:
    """Canonical ToolRequest must forbid agent-supplied `approved` booleans."""
    with pytest.raises(ValidationError):
        ToolRequest(
            task_id=uuid4(),
            agent_run_id=uuid4(),
            tool_name=ToolName.DELETE_FILE,
            arguments={"path": "main.py"},
            reason="Delete obsolete file",
            approved=True,  # type: ignore[call-arg]
        )


def test_permission_policy_and_default_matrix() -> None:
    policy = PermissionPolicy()
    assert ToolName.READ_FILE.value in DEFAULT_AGENT_TOOL_MATRIX[AgentName.PLANNER]
    assert ToolName.DELETE_FILE.value not in DEFAULT_AGENT_TOOL_MATRIX[AgentName.TESTER]

    decision = policy.evaluate(
        ToolName.READ_FILE.value,
        PermissionLevel.READ,
        agent_name=AgentName.PLANNER,
    )
    assert decision.allowed is True

    denied = policy.evaluate(
        ToolName.DELETE_FILE.value,
        PermissionLevel.DESTRUCTIVE,
        agent_name=AgentName.TESTER,
    )
    assert denied.allowed is False


async def test_audit_logger_persists_redacted_tool_call(db_session: AsyncSession) -> None:
    user = User(
        email=f"audit-{uuid4().hex[:8]}@deepslate.dev",
        password_hash=hash_password("StrongPass123!"),
    )
    db_session.add(user)
    await db_session.flush()

    project = Project(
        user_id=user.id,
        name="Audit Test Project",
        description="Verify tool_calls audit persistence.",
        workspace_id=f"ws-{uuid4().hex[:8]}",
    )
    db_session.add(project)
    await db_session.flush()

    task = Task(
        project_id=project.id,
        status=TaskStatus.EXECUTING.value,
        requirement="Verify tool_calls audit persistence.",
    )
    db_session.add(task)
    await db_session.flush()

    agent_run = AgentRun(
        task_id=task.id,
        agent_name=AgentName.DEVELOPER.value,
        input={"task_id": str(task.id)},
    )
    db_session.add(agent_run)
    await db_session.flush()

    audit_logger = ToolAuditLogger(db_session=db_session)
    call_id = uuid4()
    await audit_logger.record(
        call_id=call_id,
        task_id=task.id,
        agent_run_id=agent_run.id,
        tool_name=ToolName.CREATE_FILE.value,
        arguments={"path": "config.py", "content": "API_KEY=AIzaSyDummySecretKey123456"},
        reason="Create config",
        status=ToolStatus.SUCCESS,
        result={"path": "config.py", "size": 34},
        duration_ms=5,
    )

    row = (
        await db_session.execute(select(ToolCall).where(ToolCall.id == str(call_id)))
    ).scalar_one()
    assert row.tool_name == ToolName.CREATE_FILE.value
    assert row.status == ToolStatus.SUCCESS.value
    assert "AIzaSyDummySecretKey123456" not in row.arguments["content"]
    assert REDACTED_PLACEHOLDER in row.arguments["content"]
