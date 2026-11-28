"""DEEPSLATE Tool Registry package."""

from backend.tools.audit import ToolAuditLogger, ToolAuditRecord
from backend.tools.base import (
    BaseTool,
    ToolDefinition,
    ToolExecutionContext,
    ToolRequest,
    ToolResponse,
)
from backend.tools.exceptions import (
    ToolApprovalRequiredError,
    ToolError,
    ToolExecutionError,
    ToolPermissionError,
    ToolRegistrationError,
    ToolValidationError,
    UnknownToolError,
)
from backend.tools.permissions import (
    DEFAULT_AGENT_TOOL_MATRIX,
    PermissionDecision,
    PermissionLevel,
    PermissionPolicy,
)
from backend.tools.redaction import REDACTED_PLACEHOLDER, redact_secrets, redact_string
from backend.tools.registry import ToolRegistry

__all__ = [
    "BaseTool",
    "DEFAULT_AGENT_TOOL_MATRIX",
    "PermissionDecision",
    "PermissionLevel",
    "PermissionPolicy",
    "REDACTED_PLACEHOLDER",
    "ToolApprovalRequiredError",
    "ToolAuditLogger",
    "ToolAuditRecord",
    "ToolDefinition",
    "ToolError",
    "ToolExecutionContext",
    "ToolExecutionError",
    "ToolPermissionError",
    "ToolRegistrationError",
    "ToolRegistry",
    "ToolRequest",
    "ToolResponse",
    "ToolValidationError",
    "UnknownToolError",
    "redact_secrets",
    "redact_string",
]
