"""Pydantic schemas for the LLM Gateway request/response contract.

These are internal types shared between the gateway, router, and provider
adapters.  They are intentionally decoupled from the REST API schemas.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Message types
# ---------------------------------------------------------------------------


class LLMMessage(BaseModel):
    """A single message in an LLM conversation."""

    role: Literal["system", "user", "assistant"] = "user"
    content: str


# ---------------------------------------------------------------------------
# Usage / cost tracking
# ---------------------------------------------------------------------------


class UsageInfo(BaseModel):
    """Token usage reported by the provider."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


# ---------------------------------------------------------------------------
# Request
# ---------------------------------------------------------------------------


class GenerateRequest(BaseModel):
    """Unified request accepted by ``LLMGateway.generate()``.

    ``response_format`` is a Pydantic *class* (not an instance).  When
    supplied, the gateway will attempt to parse and validate the LLM output
    against that schema using a bounded repair loop.
    """

    messages: list[LLMMessage]
    """Full conversation history including an optional leading system message."""

    system_prompt: str | None = None
    """Optional system prompt prepended before ``messages``."""

    provider: Literal["gemini", "groq", "ollama"] | None = None
    """Explicit provider selection. When set, automatic provider fallback is disabled."""

    model: str | None = None
    """LiteLLM model string, e.g. ``"gemini/gemini-2.0-flash"`` or
    ``"groq/llama-3.3-70b-versatile"``.  When ``None`` the router selects
    the default for the given agent (or the global default)."""

    agent_name: str | None = None
    """Logical agent name used by the router to pick a default model."""

    temperature: float = Field(default=0.3, ge=0.0, le=2.0)
    max_tokens: int = Field(default=4096, ge=1)
    timeout: int = Field(default=60, ge=1, le=300)

    response_format: type[BaseModel] | None = None
    """Pydantic model class the response content must validate against."""

    # Correlation IDs — used for event logging; not forwarded to providers.
    task_id: str | None = None
    agent_run_id: str | None = None

    model_config = {"arbitrary_types_allowed": True}


# ---------------------------------------------------------------------------
# Response
# ---------------------------------------------------------------------------


class GenerateResponse(BaseModel):
    """Standardized response returned by ``LLMGateway.generate()``."""

    content: str
    """Raw text content returned by the model."""

    parsed: Any | None = None
    """Validated Pydantic model instance when ``response_format`` was set."""

    provider: str
    """Provider that produced the response, e.g. ``"gemini"``, ``"groq"``, ``"ollama"``."""

    model: str
    """Actual model string used (may differ from request after fallback)."""

    usage: UsageInfo = Field(default_factory=UsageInfo)
    finish_reason: str = "stop"
    latency_ms: int = 0

    model_config = {"arbitrary_types_allowed": True}


# ---------------------------------------------------------------------------
# Internal raw response (adapter → gateway)
# ---------------------------------------------------------------------------


class RawProviderResponse(BaseModel):
    """Intermediate response returned by a ``ProviderAdapter`` to the gateway."""

    content: str
    usage: UsageInfo = Field(default_factory=UsageInfo)
    finish_reason: str = "stop"
    model: str = ""

    model_config = {"arbitrary_types_allowed": True}
