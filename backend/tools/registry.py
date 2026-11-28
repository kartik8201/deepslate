"""Centralized Tool Registry for controlled, audited tool execution."""

from __future__ import annotations

import time

from backend.schemas.common import AgentName, ToolStatus
from backend.tools.audit import ToolAuditLogger
from backend.tools.base import (
    BaseTool,
    ToolDefinition,
    ToolExecutionContext,
    ToolRequest,
    ToolResponse,
)
from backend.tools.exceptions import (
    ToolRegistrationError,
    ToolValidationError,
    UnknownToolError,
)
from backend.tools.permissions import PermissionLevel, PermissionPolicy
from backend.tools.redaction import redact_string


class ToolRegistry:
    """Centralized registry managing approved tools, permissions, and audit logs."""

    def __init__(
        self,
        *,
        permission_policy: PermissionPolicy | None = None,
        audit_logger: ToolAuditLogger | None = None,
    ) -> None:
        self._tools: dict[str, BaseTool] = {}
        self._permission_policy = permission_policy or PermissionPolicy()
        self._audit_logger = audit_logger or ToolAuditLogger()

    @property
    def audit_logger(self) -> ToolAuditLogger:
        return self._audit_logger

    # ------------------------------------------------------------------
    # Registration & discovery
    # ------------------------------------------------------------------

    def register(self, tool: BaseTool) -> None:
        """Register an approved tool instance.  Rejects invalid or duplicate names."""
        name = getattr(tool, "name", None)
        if not isinstance(name, str) or not name.strip():
            raise ToolRegistrationError("Tool must define a non-empty string 'name'")
        if name in self._tools:
            raise ToolRegistrationError(
                f"Tool '{name}' is already registered in ToolRegistry"
            )
        self._tools[name] = tool

    def get(self, name: str) -> BaseTool:
        """Retrieve a registered tool by name, or raise ``UnknownToolError``."""
        if name not in self._tools:
            raise UnknownToolError(name)
        return self._tools[name]

    def has_tool(self, name: str) -> bool:
        """Return True if ``name`` is registered."""
        return name in self._tools

    def list_tools(self) -> list[ToolDefinition]:
        """Return metadata definitions for all registered tools."""
        return [tool.to_definition() for tool in self._tools.values()]

    # ------------------------------------------------------------------
    # Controlled invocation
    # ------------------------------------------------------------------

    async def invoke(
        self,
        request: ToolRequest,
        *,
        agent_name: AgentName | None = None,
        allowed_levels: set[PermissionLevel] | frozenset[PermissionLevel] | None = None,
        workspace_id: str | None = None,
    ) -> ToolResponse:
        """Validate, authorize, execute, and audit a tool invocation."""
        started = time.perf_counter()
        effective_agent = agent_name if agent_name is not None else request.agent_name

        # 1. Lookup tool
        try:
            tool = self.get(request.tool_name)
        except UnknownToolError as exc:
            duration_ms = int((time.perf_counter() - started) * 1000)
            error_payload = {"code": exc.code, "message": exc.message}
            await self._audit_logger.record(
                call_id=request.call_id,
                task_id=request.task_id,
                agent_run_id=request.agent_run_id,
                tool_name=request.tool_name,
                arguments=request.arguments,
                reason=request.reason,
                status=ToolStatus.FAILED,
                error=error_payload,
                duration_ms=duration_ms,
            )
            return ToolResponse(
                call_id=request.call_id,
                status=ToolStatus.FAILED,
                error=error_payload,
                duration_ms=duration_ms,
            )

        # 2. Enforce permission policy & destructive approval requirement
        decision = self._permission_policy.evaluate(
            tool.name,
            tool.permission_level,
            agent_name=effective_agent,
            approved=request.approved,
            allowed_levels=allowed_levels,
        )
        if not decision.allowed:
            duration_ms = int((time.perf_counter() - started) * 1000)
            if decision.requires_approval:
                status = ToolStatus.AWAITING_APPROVAL
                code = "APPROVAL_REQUIRED"
            else:
                status = ToolStatus.DENIED
                code = "PERMISSION_DENIED"
            error_payload = {"code": code, "message": decision.reason}
            await self._audit_logger.record(
                call_id=request.call_id,
                task_id=request.task_id,
                agent_run_id=request.agent_run_id,
                tool_name=tool.name,
                arguments=request.arguments,
                reason=request.reason,
                status=status,
                error=error_payload,
                duration_ms=duration_ms,
            )
            return ToolResponse(
                call_id=request.call_id,
                status=status,
                error=error_payload,
                duration_ms=duration_ms,
            )

        # 3. Validate tool arguments before execution
        try:
            validated_input = tool.validate_input(request.arguments)
        except ToolValidationError as exc:
            duration_ms = int((time.perf_counter() - started) * 1000)
            error_payload = {"code": exc.code, "message": exc.message}
            await self._audit_logger.record(
                call_id=request.call_id,
                task_id=request.task_id,
                agent_run_id=request.agent_run_id,
                tool_name=tool.name,
                arguments=request.arguments,
                reason=request.reason,
                status=ToolStatus.FAILED,
                error=error_payload,
                duration_ms=duration_ms,
            )
            return ToolResponse(
                call_id=request.call_id,
                status=ToolStatus.FAILED,
                error=error_payload,
                duration_ms=duration_ms,
            )

        # 4. Execute approved tool implementation
        exec_context = ToolExecutionContext(
            call_id=request.call_id,
            task_id=str(request.task_id),
            agent_run_id=str(request.agent_run_id),
            agent_name=effective_agent,
            workspace_id=workspace_id,
        )
        try:
            result = await tool.execute(validated_input, exec_context)
        except Exception as exc:
            duration_ms = int((time.perf_counter() - started) * 1000)
            safe_message = redact_string(str(exc)) or type(exc).__name__
            error_payload = {
                "code": "EXECUTION_ERROR",
                "message": safe_message,
                "exception_type": type(exc).__name__,
            }
            await self._audit_logger.record(
                call_id=request.call_id,
                task_id=request.task_id,
                agent_run_id=request.agent_run_id,
                tool_name=tool.name,
                arguments=request.arguments,
                reason=request.reason,
                status=ToolStatus.FAILED,
                error=error_payload,
                duration_ms=duration_ms,
            )
            return ToolResponse(
                call_id=request.call_id,
                status=ToolStatus.FAILED,
                error=error_payload,
                duration_ms=duration_ms,
            )

        duration_ms = int((time.perf_counter() - started) * 1000)
        await self._audit_logger.record(
            call_id=request.call_id,
            task_id=request.task_id,
            agent_run_id=request.agent_run_id,
            tool_name=tool.name,
            arguments=request.arguments,
            reason=request.reason,
            status=ToolStatus.SUCCESS,
            result=result,
            duration_ms=duration_ms,
        )
        return ToolResponse(
            call_id=request.call_id,
            status=ToolStatus.SUCCESS,
            result=result,
            duration_ms=duration_ms,
        )
