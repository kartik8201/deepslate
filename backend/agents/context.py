"""Execution context, metadata, and result models for DEEPSLATE agents.

Aligned with ``docs/API_CONTRACTS.md`` Section 7.2 (``AgentContext`` & ``AgentResult``).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

from backend.llm.schemas import UsageInfo
from backend.schemas.common import AgentName, TaskStatus, ToolName


class AgentContext(BaseModel):
    """Shared execution context passed by the orchestrator to every agent."""

    task_id: UUID
    project_id: UUID
    workspace_id: str
    agent_run_id: UUID
    user_requirement: str
    current_state: TaskStatus
    architecture: dict[str, Any] | None = None
    implementation_plan: dict[str, Any] | None = None
    previous_agent_outputs: dict[str, Any] = Field(default_factory=dict)
    execution_history: list[dict[str, Any]] = Field(default_factory=list)
    available_tools: list[ToolName] = Field(default_factory=list)
    constraints: dict[str, Any] = Field(default_factory=dict)


class AgentExecutionMetadata(BaseModel):
    """Operational telemetry captured during an agent invocation."""

    provider: str | None = None
    model: str | None = None
    latency_ms: int = 0
    finish_reason: str | None = None
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    completed_at: datetime | None = None


class AgentResult(BaseModel):
    """Standardized result returned by ``BaseAgent.execute()``."""

    agent_name: AgentName
    success: bool
    output: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    usage: UsageInfo = Field(default_factory=UsageInfo)
    metadata: AgentExecutionMetadata = Field(default_factory=AgentExecutionMetadata)
