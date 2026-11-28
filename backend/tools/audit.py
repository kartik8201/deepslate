"""Audit logging for tool invocations with secret redaction and ToolCall DB persistence."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database.models import ToolCall
from backend.schemas.common import ToolStatus
from backend.tools.redaction import redact_secrets, redact_string

logger = logging.getLogger(__name__)


class ToolAuditRecord(BaseModel):
    """Redacted audit record captured for every tool invocation."""

    call_id: str
    task_id: str
    agent_run_id: str
    tool_name: str
    arguments: dict[str, Any]
    reason: str
    status: ToolStatus
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    duration_ms: int = 0
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class ToolAuditLogger:
    """Records redacted tool invocations in memory and optionally in ``tool_calls``."""

    def __init__(self, db_session: AsyncSession | None = None) -> None:
        self._db_session = db_session
        self.records: list[ToolAuditRecord] = []

    async def record(
        self,
        *,
        call_id: UUID | str,
        task_id: UUID | str,
        agent_run_id: UUID | str,
        tool_name: str,
        arguments: dict[str, Any],
        reason: str,
        status: ToolStatus,
        result: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        duration_ms: int = 0,
    ) -> ToolAuditRecord:
        """Redact secrets and record the tool invocation."""
        redacted_args = redact_secrets(arguments)
        redacted_reason = redact_string(reason)
        redacted_result = redact_secrets(result) if result is not None else None
        redacted_error = redact_secrets(error) if error is not None else None

        audit_record = ToolAuditRecord(
            call_id=str(call_id),
            task_id=str(task_id),
            agent_run_id=str(agent_run_id),
            tool_name=tool_name,
            arguments=redacted_args if isinstance(redacted_args, dict) else {},
            reason=redacted_reason,
            status=status,
            result=redacted_result if isinstance(redacted_result, dict) else None,
            error=redacted_error if isinstance(redacted_error, dict) else None,
            duration_ms=duration_ms,
        )
        self.records.append(audit_record)

        logger.info(
            "tool_call id=%s tool=%s status=%s duration_ms=%d",
            audit_record.call_id,
            audit_record.tool_name,
            audit_record.status.value,
            audit_record.duration_ms,
        )

        if self._db_session is not None:
            db_row = ToolCall(
                id=audit_record.call_id,
                task_id=audit_record.task_id,
                agent_run_id=audit_record.agent_run_id,
                tool_name=audit_record.tool_name,
                arguments=audit_record.arguments,
                reason=audit_record.reason,
                status=audit_record.status.value,
                result=audit_record.result,
                error=audit_record.error,
                duration_ms=audit_record.duration_ms,
            )
            self._db_session.add(db_row)
            await self._db_session.flush()

        return audit_record
