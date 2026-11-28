"""Task, agent run, message, event, tool call, approval, and artifact schemas."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from backend.schemas.common import (
    AgentName,
    AgentRunStatus,
    ApprovalStatus,
    ArtifactType,
    ErrorDetail,
    EventType,
    TaskStatus,
    ToolName,
    ToolStatus,
)


class CreateTaskRequest(BaseModel):
    requirement: str = Field(min_length=10, max_length=10000)
    model_preference: str | None = Field(default=None, max_length=64)


class TaskResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    task_id: UUID = Field(validation_alias=AliasChoices("task_id", "id"))
    project_id: UUID
    status: TaskStatus
    requirement: str
    model_preference: str | None = None
    retry_count: int = 0
    debug_cycle_count: int = 0
    error_message: str | None = None
    created_at: datetime
    updated_at: datetime


class AgentRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    task_id: UUID
    agent_name: AgentName
    status: AgentRunStatus
    model_used: str | None = None
    input: dict[str, Any] | None = None
    output: dict[str, Any] | None = None
    error: str | None = None
    started_at: datetime
    completed_at: datetime | None = None


class MessageResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    agent_run_id: UUID
    role: Literal["system", "user", "assistant", "tool"]
    content: str
    token_count: int | None = None
    created_at: datetime


class TaskEventEnvelope(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    event_id: UUID = Field(validation_alias=AliasChoices("event_id", "id"))
    task_id: UUID
    sequence: int = Field(ge=1)
    type: EventType = Field(validation_alias=AliasChoices("type", "event_type"))
    timestamp: datetime = Field(validation_alias=AliasChoices("timestamp", "created_at"))
    data: dict[str, Any] = Field(validation_alias=AliasChoices("data", "payload"))


class ToolCallResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    task_id: UUID
    agent_run_id: UUID
    tool_name: ToolName
    arguments: dict[str, Any]
    reason: str
    status: ToolStatus
    result: dict[str, Any] | None = None
    error: ErrorDetail | dict[str, Any] | None = None
    duration_ms: int | None = None
    created_at: datetime


class ApprovalDecisionRequest(BaseModel):
    decision: Literal["approved", "rejected"]
    comment: str | None = Field(default=None, max_length=1000)


class ApprovalRequestResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    task_id: UUID
    agent_run_id: UUID
    tool_call_id: UUID
    action_type: str
    summary: str
    arguments: dict[str, Any]
    status: ApprovalStatus
    comment: str | None = None
    created_at: datetime
    resolved_at: datetime | None = None


class ApprovalDecisionResponse(BaseModel):
    id: UUID
    task_id: UUID
    status: ApprovalStatus
    comment: str | None = None
    task_status: TaskStatus
    resolved_at: datetime


class ArtifactResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    task_id: UUID
    file_path: str
    artifact_type: ArtifactType
    size_bytes: int
    download_url: str | None = None
    created_at: datetime
