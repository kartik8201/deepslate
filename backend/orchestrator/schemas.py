"""Pydantic schemas for the DEEPSLATE MVP Orchestrator."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from backend.agents.context import AgentContext, AgentResult
from backend.llm.schemas import UsageInfo
from backend.schemas.common import AgentName, TaskStatus
from backend.tools.registry import ToolResponse

OrchestrationEventType = Literal[
    "pipeline.started",
    "agent.started",
    "agent.completed",
    "agent.failed",
    "tool.completed",
    "tool.failed",
    "pipeline.completed",
    "pipeline.failed",
    "pipeline.cancelled",
]


class OrchestrationConfig(BaseModel):
    """Configuration for the MVP ``Orchestrator``."""

    default_temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    default_max_tokens: int = Field(default=4096, ge=1)
    default_timeout: int = Field(default=60, ge=1, le=300)
    tool_timeout_seconds: int = Field(default=60, ge=1, le=300)


class OrchestrationEvent(BaseModel):
    """Structured progress event emitted during ``Orchestrator.run_task()``."""

    event_type: OrchestrationEventType
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    task_id: UUID
    planned_task_id: str | None = None
    agent_name: AgentName | None = None
    status: TaskStatus
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class OrchestrationResult(BaseModel):
    """Structured final result returned by ``Orchestrator.run_task()``."""

    success: bool
    final_status: TaskStatus
    task_id: UUID
    project_id: UUID
    workspace_id: str
    agent_results: list[AgentResult] = Field(default_factory=list)
    tool_responses: list[ToolResponse] = Field(default_factory=list)
    planner_output: dict[str, Any] | None = None
    architecture_output: dict[str, Any] | None = None
    developer_outputs: dict[str, dict[str, Any]] = Field(default_factory=dict)
    testing_outputs: dict[str, dict[str, Any]] = Field(default_factory=dict)
    execution_history: list[dict[str, Any]] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    total_usage: UsageInfo = Field(default_factory=UsageInfo)
    total_latency_ms: int = 0
    context: AgentContext | None = None
