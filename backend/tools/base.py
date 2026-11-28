"""Base tool interface and request/response contracts for DEEPSLATE."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, ValidationError

from backend.schemas.common import AgentName, ToolStatus
from backend.tools.exceptions import ToolValidationError
from backend.tools.permissions import PermissionLevel


class ToolRequest(BaseModel):
    """Standardized tool invocation request (aligned with API_CONTRACTS.md 8.3)."""

    call_id: UUID = Field(default_factory=uuid4)
    task_id: UUID | str
    agent_run_id: UUID | str
    tool_name: str = Field(min_length=1, max_length=64)
    arguments: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(default="")
    approved: bool = False
    agent_name: AgentName | None = None


class ToolResponse(BaseModel):
    """Standardized tool invocation response (aligned with API_CONTRACTS.md 8.3)."""

    call_id: UUID
    status: ToolStatus
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    duration_ms: int = 0


class ToolDefinition(BaseModel):
    """Public metadata describing a registered tool."""

    name: str
    description: str
    permission_level: PermissionLevel
    input_schema: dict[str, Any]


class ToolExecutionContext(BaseModel):
    """Contextual metadata passed to a tool during execution."""

    call_id: UUID
    task_id: str
    agent_run_id: str
    agent_name: AgentName | None = None
    workspace_id: str | None = None


class BaseTool(ABC):
    """Abstract base class for all approved DEEPSLATE tools."""

    name: str
    description: str
    input_schema: type[BaseModel]
    permission_level: PermissionLevel

    def validate_input(self, arguments: dict[str, Any]) -> BaseModel:
        """Validate raw ``arguments`` against ``self.input_schema``."""
        if not isinstance(arguments, dict):
            raise ToolValidationError(
                f"Arguments for tool '{self.name}' must be a mapping"
            )
        try:
            return self.input_schema.model_validate(arguments)
        except ValidationError as exc:
            raise ToolValidationError(
                f"Invalid arguments for tool '{self.name}': {exc}"
            ) from exc

    @abstractmethod
    async def execute(
        self,
        validated_input: BaseModel,
        context: ToolExecutionContext | None = None,
    ) -> dict[str, Any]:
        """Execute the approved tool with already-validated input."""

    def to_definition(self) -> ToolDefinition:
        """Return a serializable metadata definition for this tool."""
        return ToolDefinition(
            name=self.name,
            description=self.description,
            permission_level=self.permission_level,
            input_schema=self.input_schema.model_json_schema(),
        )
