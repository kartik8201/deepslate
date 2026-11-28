"""Mocked unit tests for the DEEPSLATE Tool Registry, permissions, and audit logging."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database.models import AgentRun, Project, Task, ToolCall, User
from backend.schemas.common import AgentName, TaskStatus, ToolName, ToolStatus
from backend.services.security import hash_password
from backend.tools import (
    BaseTool,
    PermissionLevel,
    REDACTED_PLACEHOLDER,
    ToolAuditLogger,
    ToolExecutionContext,
    ToolRegistrationError,
    ToolRegistry,
    ToolRequest,
    ToolValidationError,
    UnknownToolError,
    redact_secrets,
)


# ---------------------------------------------------------------------------
# Mock tools (never execute host commands or touch filesystem)
# ---------------------------------------------------------------------------


class _ReadFileInput(BaseModel):
    path: str = Field(min_length=1)


class _MockReadFileTool(BaseTool):
    name = ToolName.READ_FILE.value
    description = "Mock read_file tool."
    input_schema = _ReadFileInput
    permission_level = PermissionLevel.READ

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def execute(
        self,
        validated_input: BaseModel,
        context: ToolExecutionContext | None = None,
    ) -> dict[str, Any]:
        assert isinstance(validated_input, _ReadFileInput)
        self.calls.append({"path": validated_input.path, "context": context})
        return {"path": validated_input.path, "content": "print('ok')", "total_lines": 1}


class _CreateFileInput(BaseModel):
    path: str = Field(min_length=1)
    content: str = Field(min_length=1)


class _MockCreateFileTool(BaseTool):
    name = ToolName.CREATE_FILE.value
    description = "Mock create_file tool."
    input_schema = _CreateFileInput
    permission_level = PermissionLevel.WRITE

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def execute(
        self,
        validated_input: BaseModel,
        context: ToolExecutionContext | None = None,
    ) -> dict[str, Any]:
        assert isinstance(validated_input, _CreateFileInput)
        self.calls.append({"path": validated_input.path, "content": validated_input.content})
        return {"path": validated_input.path, "size_bytes": len(validated_input.content), "created": True}


class _DeleteFileInput(BaseModel):
    path: str = Field(min_length=1)


class _MockDeleteFileTool(BaseTool):
    name = ToolName.DELETE_FILE.value
    description = "Mock destructive delete_file tool."
    input_schema = _DeleteFileInput
    permission_level = PermissionLevel.DESTRUCTIVE

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def execute(
        self,
        validated_input: BaseModel,
        context: ToolExecutionContext | None = None,
    ) -> dict[str, Any]:
        assert isinstance(validated_input, _DeleteFileInput)
        self.calls.append(validated_input.path)
        return {"path": validated_input.path, "deleted": True}


class _ExecuteCmdInput(BaseModel):
    command: str = Field(min_length=1)
    api_key: str | None = None


class _MockFailingExecuteTool(BaseTool):
    name = ToolName.EXECUTE_COMMAND.value
    description = "Mock execute_command tool that raises an error containing a secret."
    input_schema = _ExecuteCmdInput
    permission_level = PermissionLevel.EXECUTE

    async def execute(
        self,
        validated_input: BaseModel,
        context: ToolExecutionContext | None = None,
    ) -> dict[str, Any]:
        raise RuntimeError("Command failed with token=sk-supersecretkey123456")


def _make_request(
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    approved: bool = False,
    agent_name: AgentName | None = None,
    reason: str = "Unit test invocation",
) -> ToolRequest:
    return ToolRequest(
        task_id=uuid4(),
        agent_run_id=uuid4(),
        tool_name=tool_name,
        arguments=arguments or {},
        reason=reason,
        approved=approved,
        agent_name=agent_name,
    )


# ---------------------------------------------------------------------------
# Registration & Lookup
# ---------------------------------------------------------------------------


class TestToolRegistrationAndLookup:
    def test_register_lookup_and_list_tools(self) -> None:
        registry = ToolRegistry()
        read_tool = _MockReadFileTool()
        create_tool = _MockCreateFileTool()

        registry.register(read_tool)
        registry.register(create_tool)

        assert registry.has_tool(ToolName.READ_FILE.value) is True
        assert registry.has_tool("unknown_tool") is False
        assert registry.get(ToolName.READ_FILE.value) is read_tool
        assert registry.get(ToolName.CREATE_FILE.value) is create_tool

        definitions = registry.list_tools()
        assert len(definitions) == 2
        names = {d.name for d in definitions}
        assert names == {ToolName.READ_FILE.value, ToolName.CREATE_FILE.value}
        assert all("properties" in d.input_schema for d in definitions)

    def test_duplicate_registration_rejected(self) -> None:
        registry = ToolRegistry()
        registry.register(_MockReadFileTool())

        with pytest.raises(ToolRegistrationError, match="already registered"):
            registry.register(_MockReadFileTool())

    def test_empty_tool_name_rejected(self) -> None:
        class _UnnamedTool(BaseTool):
            name = "   "
            description = "Invalid"
            input_schema = _ReadFileInput
            permission_level = PermissionLevel.READ

            async def execute(
                self, validated_input: BaseModel, context: ToolExecutionContext | None = None
            ) -> dict[str, Any]:
                return {}

        registry = ToolRegistry()
        with pytest.raises(ToolRegistrationError, match="non-empty"):
            registry.register(_UnnamedTool())

    def test_unknown_tool_lookup_raises(self) -> None:
        registry = ToolRegistry()
        with pytest.raises(UnknownToolError, match="nonexistent"):
            registry.get("nonexistent")

    async def test_unknown_tool_invoke_returns_failed_and_audits(self) -> None:
        registry = ToolRegistry()
        resp = await registry.invoke(_make_request("nonexistent"))

        assert resp.status == ToolStatus.FAILED
        assert resp.error is not None
        assert resp.error["code"] == "UNKNOWN_TOOL"
        assert len(registry.audit_logger.records) == 1
        assert registry.audit_logger.records[0].status == ToolStatus.FAILED


# ---------------------------------------------------------------------------
# Argument Validation
# ---------------------------------------------------------------------------


class TestArgumentValidation:
    def test_direct_validate_input_raises_on_invalid_args(self) -> None:
        tool = _MockReadFileTool()
        with pytest.raises(ToolValidationError):
            tool.validate_input({})

    async def test_invoke_rejects_invalid_arguments_before_execute(self) -> None:
        registry = ToolRegistry()
        create_tool = _MockCreateFileTool()
        registry.register(create_tool)

        resp = await registry.invoke(
            _make_request(
                ToolName.CREATE_FILE.value,
                arguments={"path": ""},  # missing content, empty path
                agent_name=AgentName.DEVELOPER,
            )
        )

        assert resp.status == ToolStatus.FAILED
        assert resp.error is not None
        assert resp.error["code"] == "VALIDATION_ERROR"
        assert len(create_tool.calls) == 0


# ---------------------------------------------------------------------------
# Permissions & Destructive Approval
# ---------------------------------------------------------------------------


class TestPermissionEnforcement:
    async def test_agent_permission_matrix_enforced(self) -> None:
        registry = ToolRegistry()
        create_tool = _MockCreateFileTool()
        registry.register(create_tool)

        # Planner is NOT allowed to invoke create_file
        resp = await registry.invoke(
            _make_request(
                ToolName.CREATE_FILE.value,
                arguments={"path": "app.py", "content": "print(1)"},
                agent_name=AgentName.PLANNER,
            )
        )

        assert resp.status == ToolStatus.DENIED
        assert resp.error is not None
        assert resp.error["code"] == "PERMISSION_DENIED"
        assert len(create_tool.calls) == 0

    async def test_allowed_levels_policy_enforced(self) -> None:
        registry = ToolRegistry()
        create_tool = _MockCreateFileTool()
        registry.register(create_tool)

        resp = await registry.invoke(
            _make_request(
                ToolName.CREATE_FILE.value,
                arguments={"path": "app.py", "content": "print(1)"},
                agent_name=AgentName.DEVELOPER,
            ),
            allowed_levels={PermissionLevel.READ},
        )

        assert resp.status == ToolStatus.DENIED
        assert resp.error is not None
        assert resp.error["code"] == "PERMISSION_DENIED"
        assert len(create_tool.calls) == 0

    async def test_destructive_tool_requires_explicit_approval(self) -> None:
        registry = ToolRegistry()
        delete_tool = _MockDeleteFileTool()
        registry.register(delete_tool)

        # Without approval -> AWAITING_APPROVAL, not executed
        unapproved_resp = await registry.invoke(
            _make_request(
                ToolName.DELETE_FILE.value,
                arguments={"path": "old.py"},
                agent_name=AgentName.DEVELOPER,
                approved=False,
            )
        )
        assert unapproved_resp.status == ToolStatus.AWAITING_APPROVAL
        assert unapproved_resp.error is not None
        assert unapproved_resp.error["code"] == "APPROVAL_REQUIRED"
        assert len(delete_tool.calls) == 0

        # With explicit approval -> SUCCESS, executed
        approved_resp = await registry.invoke(
            _make_request(
                ToolName.DELETE_FILE.value,
                arguments={"path": "old.py"},
                agent_name=AgentName.DEVELOPER,
                approved=True,
            )
        )
        assert approved_resp.status == ToolStatus.SUCCESS
        assert approved_resp.result == {"path": "old.py", "deleted": True}
        assert delete_tool.calls == ["old.py"]


# ---------------------------------------------------------------------------
# Execution, Audit Logging, & Secret Redaction
# ---------------------------------------------------------------------------


class TestExecutionAndAuditLogging:
    async def test_execution_success_and_audit_record(self) -> None:
        registry = ToolRegistry()
        read_tool = _MockReadFileTool()
        registry.register(read_tool)

        req = _make_request(
            ToolName.READ_FILE.value,
            arguments={"path": "backend/main.py"},
            agent_name=AgentName.PLANNER,
            reason="Inspect entry point",
        )
        resp = await registry.invoke(req, workspace_id="ws-1")

        assert resp.status == ToolStatus.SUCCESS
        assert resp.result == {"path": "backend/main.py", "content": "print('ok')", "total_lines": 1}
        assert resp.duration_ms >= 0
        assert len(read_tool.calls) == 1

        assert len(registry.audit_logger.records) == 1
        record = registry.audit_logger.records[0]
        assert record.tool_name == ToolName.READ_FILE.value
        assert record.status == ToolStatus.SUCCESS
        assert record.arguments == {"path": "backend/main.py"}
        assert record.reason == "Inspect entry point"

    async def test_execution_failure_redacts_secrets_in_error_and_args(self) -> None:
        registry = ToolRegistry()
        registry.register(_MockFailingExecuteTool())

        req = _make_request(
            ToolName.EXECUTE_COMMAND.value,
            arguments={
                "command": "pytest",
                "api_key": "gsk_very_secret_key_12345678",
            },
            agent_name=AgentName.TESTER,
            reason="Run tests with Authorization: Bearer secret_jwt_token_value",
        )
        resp = await registry.invoke(req)

        assert resp.status == ToolStatus.FAILED
        assert resp.error is not None
        assert resp.error["code"] == "EXECUTION_ERROR"
        assert "sk-supersecretkey123456" not in resp.error["message"]
        assert REDACTED_PLACEHOLDER in resp.error["message"]

        record = registry.audit_logger.records[0]
        assert record.arguments["api_key"] == REDACTED_PLACEHOLDER
        assert "gsk_very_secret_key_12345678" not in str(record.arguments)
        assert "secret_jwt_token_value" not in record.reason
        assert REDACTED_PLACEHOLDER in record.reason

    def test_redact_secrets_nested_structures(self) -> None:
        payload = {
            "password": "MySecretPassword!",
            "nested": {
                "auth_token": "tok-123",
                "safe": "hello",
                "items": [{"client_secret": "xyz"}, "Bearer abc.def.ghi"],
            },
        }
        redacted = redact_secrets(payload)
        assert redacted["password"] == REDACTED_PLACEHOLDER
        assert redacted["nested"]["auth_token"] == REDACTED_PLACEHOLDER
        assert redacted["nested"]["safe"] == "hello"
        assert redacted["nested"]["items"][0]["client_secret"] == REDACTED_PLACEHOLDER
        assert redacted["nested"]["items"][1] == f"Bearer {REDACTED_PLACEHOLDER}"

    async def test_audit_logger_persists_to_tool_calls_table(
        self, db_session: AsyncSession
    ) -> None:
        user = User(
            email="audit-tester@deepslate.dev",
            password_hash=hash_password("StrongPassword123!"),
        )
        db_session.add(user)
        await db_session.flush()

        project = Project(
            user_id=user.id,
            name="Audit Test Project",
            description="Audit logging test project",
        )
        db_session.add(project)
        await db_session.flush()

        task = Task(
            project_id=project.id,
            requirement="Run audit test",
            status=TaskStatus.DEVELOPING.value,
        )
        db_session.add(task)
        await db_session.flush()

        agent_run = AgentRun(
            task_id=task.id,
            agent_name=AgentName.DEVELOPER.value,
            status="RUNNING",
            input={"step": 1},
        )
        db_session.add(agent_run)
        await db_session.flush()

        audit_logger = ToolAuditLogger(db_session=db_session)
        registry = ToolRegistry(audit_logger=audit_logger)
        registry.register(_MockCreateFileTool())

        req = ToolRequest(
            task_id=task.id,
            agent_run_id=agent_run.id,
            tool_name=ToolName.CREATE_FILE.value,
            arguments={"path": "app.py", "content": "api_key=AIzaSyDummySecretKey123456"},
            reason="Create app entry point",
            agent_name=AgentName.DEVELOPER,
        )
        resp = await registry.invoke(req)
        assert resp.status == ToolStatus.SUCCESS

        row = (
            await db_session.execute(
                select(ToolCall).where(ToolCall.id == str(req.call_id))
            )
        ).scalar_one()
        assert row.tool_name == ToolName.CREATE_FILE.value
        assert row.status == ToolStatus.SUCCESS.value
        assert "AIzaSyDummySecretKey123456" not in row.arguments["content"]
        assert REDACTED_PLACEHOLDER in row.arguments["content"]
