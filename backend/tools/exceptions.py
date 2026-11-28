"""Exceptions for the DEEPSLATE Tool Registry."""

from __future__ import annotations


class ToolError(Exception):
    """Base exception for all Tool Registry errors."""

    def __init__(self, message: str, code: str = "TOOL_ERROR") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class ToolRegistrationError(ToolError):
    """Raised when registering an invalid or duplicate tool."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="TOOL_REGISTRATION_ERROR")


class UnknownToolError(ToolError):
    """Raised when looking up or invoking an unregistered tool."""

    def __init__(self, tool_name: str) -> None:
        super().__init__(f"Unknown tool: '{tool_name}'", code="UNKNOWN_TOOL")
        self.tool_name = tool_name


class ToolValidationError(ToolError):
    """Raised when tool arguments fail Pydantic schema validation."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="VALIDATION_ERROR")


class ToolPermissionError(ToolError):
    """Raised when an agent or caller lacks permission for a tool."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="PERMISSION_DENIED")


class ToolApprovalRequiredError(ToolError):
    """Raised when a destructive tool is invoked without explicit approval."""

    def __init__(self, tool_name: str) -> None:
        super().__init__(
            f"Tool '{tool_name}' requires explicit approval before execution",
            code="APPROVAL_REQUIRED",
        )
        self.tool_name = tool_name


class ToolExecutionError(ToolError):
    """Raised when an approved tool fails during execution."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="EXECUTION_ERROR")
