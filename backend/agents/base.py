"""Reusable BaseAgent abstraction for all DEEPSLATE AI agents.

Agents communicate with LLMs exclusively through ``LLMGateway`` and never
import provider SDKs directly.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel

from backend.agents.context import AgentContext, AgentExecutionMetadata, AgentResult
from backend.llm.exceptions import LLMError
from backend.llm.gateway import LLMGateway
from backend.llm.schemas import GenerateRequest, GenerateResponse, LLMMessage
from backend.schemas.common import AgentName

logger = logging.getLogger(__name__)


class BaseAgent(ABC):
    """Abstract base class for specialized DEEPSLATE agents."""

    name: AgentName
    role: str
    system_prompt: str
    output_schema: type[BaseModel] | None = None

    def __init__(
        self,
        gateway: LLMGateway,
        default_temperature: float = 0.2,
        default_max_tokens: int = 4096,
        default_timeout: int = 60,
    ) -> None:
        self._gateway = gateway
        self._default_temperature = default_temperature
        self._default_max_tokens = default_max_tokens
        self._default_timeout = default_timeout

    # ------------------------------------------------------------------
    # Subclass hooks
    # ------------------------------------------------------------------

    def get_system_prompt(self, context: AgentContext) -> str:
        """Return system instructions for this agent invocation."""
        return self.system_prompt

    def validate_input(self, context: AgentContext) -> None:
        """Validate ``context`` before calling the LLM gateway.

        Subclasses may override to enforce agent-specific preconditions.
        Raise ``ValueError`` on invalid input.
        """

    @abstractmethod
    def build_messages(self, context: AgentContext) -> list[LLMMessage]:
        """Construct the conversation messages from ``context``."""

    def post_process(
        self,
        parsed: BaseModel | None,
        raw_content: str,
        context: AgentContext,
    ) -> dict[str, Any]:
        """Transform the validated output into a JSON-serializable dict."""
        if parsed is not None:
            return parsed.model_dump(mode="json")
        return {"content": raw_content}

    # ------------------------------------------------------------------
    # Execution template
    # ------------------------------------------------------------------

    async def execute(self, context: AgentContext) -> AgentResult:
        """Execute the agent against ``context`` via ``LLMGateway``."""
        started_at = datetime.now(UTC)

        try:
            self.validate_input(context)
        except ValueError as exc:
            return AgentResult(
                agent_name=self.name,
                success=False,
                output={},
                error=str(exc),
                metadata=AgentExecutionMetadata(
                    started_at=started_at,
                    completed_at=datetime.now(UTC),
                ),
            )

        messages = self.build_messages(context)
        model_pref = context.constraints.get("model_preference")
        provider_pref = context.constraints.get("provider")
        temperature = float(context.constraints.get("temperature", self._default_temperature))
        max_tokens = int(context.constraints.get("max_tokens", self._default_max_tokens))
        timeout = int(context.constraints.get("timeout_seconds", self._default_timeout))

        request = GenerateRequest(
            system_prompt=self.get_system_prompt(context),
            messages=messages,
            provider=provider_pref,
            model=model_pref,
            agent_name=self.name.value,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            response_format=self.output_schema,
            task_id=str(context.task_id),
            agent_run_id=str(context.agent_run_id),
        )

        try:
            response: GenerateResponse = await self._gateway.generate(request)
        except LLMError as exc:
            logger.warning(
                "Agent %s failed on task_id=%s: %s",
                self.name.value,
                context.task_id,
                type(exc).__name__,
            )
            return AgentResult(
                agent_name=self.name,
                success=False,
                output={},
                error=str(exc),
                metadata=AgentExecutionMetadata(
                    provider=exc.provider,
                    started_at=started_at,
                    completed_at=datetime.now(UTC),
                ),
            )
        except Exception as exc:
            logger.exception(
                "Unexpected error in agent %s for task_id=%s",
                self.name.value,
                context.task_id,
            )
            return AgentResult(
                agent_name=self.name,
                success=False,
                output={},
                error=f"Agent execution failed: {type(exc).__name__}",
                metadata=AgentExecutionMetadata(
                    started_at=started_at,
                    completed_at=datetime.now(UTC),
                ),
            )

        if self.output_schema is not None and response.parsed is None:
            return AgentResult(
                agent_name=self.name,
                success=False,
                output={},
                error="LLM response did not produce a validated structured output",
                usage=response.usage,
                metadata=AgentExecutionMetadata(
                    provider=response.provider,
                    model=response.model,
                    latency_ms=response.latency_ms,
                    finish_reason=response.finish_reason,
                    started_at=started_at,
                    completed_at=datetime.now(UTC),
                ),
            )

        try:
            output_data = self.post_process(response.parsed, response.content, context)
        except Exception as exc:
            return AgentResult(
                agent_name=self.name,
                success=False,
                output={},
                error=f"Output post-processing failed: {exc}",
                usage=response.usage,
                metadata=AgentExecutionMetadata(
                    provider=response.provider,
                    model=response.model,
                    latency_ms=response.latency_ms,
                    finish_reason=response.finish_reason,
                    started_at=started_at,
                    completed_at=datetime.now(UTC),
                ),
            )

        return AgentResult(
            agent_name=self.name,
            success=True,
            output=output_data,
            usage=response.usage,
            metadata=AgentExecutionMetadata(
                provider=response.provider,
                model=response.model,
                latency_ms=response.latency_ms,
                finish_reason=response.finish_reason,
                started_at=started_at,
                completed_at=datetime.now(UTC),
            ),
        )
