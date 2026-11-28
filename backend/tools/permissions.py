"""Permission levels and server-side permission policy for DEEPSLATE tools."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from backend.schemas.common import AgentName, ToolName


class PermissionLevel(str, Enum):
    """Risk classification for every registered tool."""

    READ = "READ"
    WRITE = "WRITE"
    EXECUTE = "EXECUTE"
    DESTRUCTIVE = "DESTRUCTIVE"


# Default server-side agent-to-tool permission matrix aligned with
# docs/API_CONTRACTS.md Section 8.2.
DEFAULT_AGENT_TOOL_MATRIX: dict[AgentName, frozenset[str]] = {
    AgentName.PLANNER: frozenset(
        {
            ToolName.READ_FILE.value,
            ToolName.LIST_FILES.value,
            ToolName.GET_EXECUTION_LOGS.value,
        }
    ),
    AgentName.ARCHITECT: frozenset(
        {
            ToolName.READ_FILE.value,
            ToolName.LIST_FILES.value,
            ToolName.GET_EXECUTION_LOGS.value,
        }
    ),
    AgentName.DEVELOPER: frozenset(
        {
            ToolName.READ_FILE.value,
            ToolName.LIST_FILES.value,
            ToolName.CREATE_FILE.value,
            ToolName.UPDATE_FILE.value,
            ToolName.DELETE_FILE.value,
            ToolName.EXECUTE_COMMAND.value,
            ToolName.GET_EXECUTION_LOGS.value,
        }
    ),
    AgentName.TESTER: frozenset(
        {
            ToolName.READ_FILE.value,
            ToolName.LIST_FILES.value,
            ToolName.EXECUTE_COMMAND.value,
            ToolName.RUN_TESTS.value,
            ToolName.GET_EXECUTION_LOGS.value,
        }
    ),
    AgentName.DEBUGGER: frozenset(
        {
            ToolName.READ_FILE.value,
            ToolName.LIST_FILES.value,
            ToolName.CREATE_FILE.value,
            ToolName.UPDATE_FILE.value,
            ToolName.DELETE_FILE.value,
            ToolName.EXECUTE_COMMAND.value,
            ToolName.RUN_TESTS.value,
            ToolName.GET_EXECUTION_LOGS.value,
        }
    ),
    AgentName.REVIEWER: frozenset(
        {
            ToolName.READ_FILE.value,
            ToolName.LIST_FILES.value,
            ToolName.GET_EXECUTION_LOGS.value,
        }
    ),
}


@dataclass(frozen=True)
class PermissionDecision:
    """Outcome of evaluating a tool invocation against the permission policy."""

    allowed: bool
    requires_approval: bool = False
    reason: str = ""


class PermissionPolicy:
    """Enforces permission levels, agent-level matrix, and destructive-op approvals."""

    def __init__(
        self,
        agent_tool_matrix: dict[AgentName, frozenset[str]] | None = None,
        allowed_levels: frozenset[PermissionLevel] | None = None,
    ) -> None:
        self._agent_tool_matrix = (
            agent_tool_matrix
            if agent_tool_matrix is not None
            else dict(DEFAULT_AGENT_TOOL_MATRIX)
        )
        self._allowed_levels = allowed_levels

    def evaluate(
        self,
        tool_name: str,
        permission_level: PermissionLevel,
        *,
        agent_name: AgentName | None = None,
        approved: bool = False,
        allowed_levels: set[PermissionLevel] | frozenset[PermissionLevel] | None = None,
    ) -> PermissionDecision:
        """Evaluate whether ``tool_name`` at ``permission_level`` may run."""
        effective_levels = (
            allowed_levels if allowed_levels is not None else self._allowed_levels
        )
        if effective_levels is not None and permission_level not in effective_levels:
            return PermissionDecision(
                allowed=False,
                reason=(
                    f"Permission level '{permission_level.value}' is not permitted "
                    f"for tool '{tool_name}'"
                ),
            )

        if agent_name is not None:
            allowed_tools = self._agent_tool_matrix.get(agent_name, frozenset())
            # Enforce matrix for known contract tools or any explicitly restricted agent.
            if tool_name not in allowed_tools:
                return PermissionDecision(
                    allowed=False,
                    reason=(
                        f"Agent '{agent_name.value}' is not permitted to invoke "
                        f"tool '{tool_name}'"
                    ),
                )

        if permission_level == PermissionLevel.DESTRUCTIVE and not approved:
            return PermissionDecision(
                allowed=False,
                requires_approval=True,
                reason=(
                    f"Destructive tool '{tool_name}' requires explicit approval "
                    "before execution"
                ),
            )

        return PermissionDecision(allowed=True)
