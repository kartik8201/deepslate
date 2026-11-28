"""Common enums, API envelopes, and health-check Pydantic schemas."""

from enum import Enum
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel

T = TypeVar("T")


class TaskStatus(str, Enum):
    PENDING = "PENDING"
    QUEUED = "QUEUED"
    PLANNING = "PLANNING"
    ARCHITECTING = "ARCHITECTING"
    DEVELOPING = "DEVELOPING"
    EXECUTING = "EXECUTING"
    TESTING = "TESTING"
    DEBUGGING = "DEBUGGING"
    REVIEWING = "REVIEWING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class AgentName(str, Enum):
    PLANNER = "planner"
    ARCHITECT = "architect"
    DEVELOPER = "developer"
    TESTER = "tester"
    DEBUGGER = "debugger"
    REVIEWER = "reviewer"


class AgentRunStatus(str, Enum):
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class ToolName(str, Enum):
    CREATE_FILE = "create_file"
    READ_FILE = "read_file"
    UPDATE_FILE = "update_file"
    LIST_FILES = "list_files"
    DELETE_FILE = "delete_file"
    EXECUTE_COMMAND = "execute_command"
    RUN_TESTS = "run_tests"
    GET_EXECUTION_LOGS = "get_execution_logs"


class ToolStatus(str, Enum):
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    SUCCESS = "success"
    FAILED = "failed"
    DENIED = "denied"


class ApprovalStatus(str, Enum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"


class ArtifactType(str, Enum):
    SOURCE_FILE = "source_file"
    TEST_FILE = "test_file"
    CONFIG = "config"
    DOCUMENTATION = "documentation"
    ARCHIVE = "archive"
    REPORT = "report"


class EventType(str, Enum):
    TASK_CREATED = "task.created"
    TASK_STATUS_CHANGED = "task.status_changed"
    AGENT_STARTED = "agent.started"
    AGENT_COMPLETED = "agent.completed"
    AGENT_FAILED = "agent.failed"
    LLM_REQUEST_STARTED = "llm.request_started"
    LLM_RESPONSE_RECEIVED = "llm.response_received"
    TOOL_STARTED = "tool.started"
    TOOL_COMPLETED = "tool.completed"
    TOOL_FAILED = "tool.failed"
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_RESOLVED = "approval.resolved"
    EXECUTION_STDOUT = "execution.stdout"
    EXECUTION_STDERR = "execution.stderr"
    TEST_STARTED = "test.started"
    TEST_COMPLETED = "test.completed"
    TASK_COMPLETED = "task.completed"
    TASK_FAILED = "task.failed"
    TASK_CANCELLED = "task.cancelled"


class ErrorDetail(BaseModel):
    code: str
    message: str
    details: Any | None = None


class ApiSuccessResponse(BaseModel, Generic[T]):
    success: Literal[True] = True
    data: T
    message: str


class ApiErrorResponse(BaseModel):
    success: Literal[False] = False
    error: ErrorDetail


class HealthData(BaseModel):
    status: Literal["ok", "degraded"]
    database: Literal["connected", "unavailable"]
    docker: Literal["available", "unavailable"]
    version: str
