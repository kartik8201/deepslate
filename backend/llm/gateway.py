"""LLM Gateway — central entry point for all LLM requests in DEEPSLATE.

Usage::

    gateway = LLMGateway.from_settings()
    response = await gateway.generate(GenerateRequest(
        messages=[LLMMessage(role="user", content="Hello!")],
        agent_name="planner",
        response_format=MyOutputSchema,
        task_id="...",
        agent_run_id="...",
    ))

Design:
  - ``generate()`` selects a provider via ``ModelRouter``.
  - If the response has a ``response_format``, it validates the content with
    Pydantic and runs a bounded repair loop on failure, feeding validation
    errors back as user messages.
  - After ``max_operation_retries`` repair attempts the gateway tries the
    next provider in the fallback chain (unless explicit model was requested).
  - API keys are never logged or included in exception messages.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from pydantic import BaseModel, ValidationError

from backend.config import Settings, get_settings
from backend.llm.exceptions import (
    LLMAuthenticationError,
    LLMError,
    LLMRateLimitError,
    LLMStructuredOutputError,
    LLMTimeoutError,
    ProviderUnavailableError,
)
from backend.llm.providers.base import ProviderAdapter
from backend.llm.providers.gemini import GeminiAdapter
from backend.llm.providers.groq import GroqAdapter
from backend.llm.providers.ollama import OllamaAdapter
from backend.llm.router import ModelRouter, RoutingDecision
from backend.llm.schemas import GenerateRequest, GenerateResponse, RawProviderResponse, UsageInfo

logger = logging.getLogger(__name__)


class LLMGateway:
    """Unified LLM generation interface for the DEEPSLATE orchestration layer.

    Agents must only call this class — never provider SDKs directly.
    """

    def __init__(
        self,
        router: ModelRouter,
        max_retries: int = 3,
    ) -> None:
        self._router = router
        self._max_retries = max_retries

    # ------------------------------------------------------------------
    # Factory
    # ------------------------------------------------------------------

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> "LLMGateway":
        """Create a gateway from application settings.

        Call this once at application startup and reuse the instance.
        """
        s = settings or get_settings()

        adapters: dict[str, ProviderAdapter] = {
            "gemini": GeminiAdapter(api_key=s.gemini_api_key),
            "groq": GroqAdapter(api_key=s.groq_api_key),
            "ollama": OllamaAdapter(base_url=s.ollama_base_url),
        }

        return cls(
            router=ModelRouter(adapters=adapters),
            max_retries=s.max_operation_retries,
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def generate(self, request: GenerateRequest) -> GenerateResponse:
        """Generate a completion for ``request``.

        Steps:
        1. Resolve provider + model via the router.
        2. Attempt generation up to ``max_retries`` times.
        3. If ``response_format`` is set, validate and optionally repair.
        4. On failure, walk the fallback chain (unless explicit model).
        5. Raise on exhaustion.
        """
        try:
            decision = self._router.resolve(
                model=request.model,
                agent_name=request.agent_name,
                provider=request.provider,
            )
        except ValueError as exc:
            raise LLMError(str(exc)) from exc

        logger.debug(
            "LLM generate: provider=%s model=%s explicit=%s task_id=%s",
            decision.provider_name,
            decision.model,
            decision.is_explicit,
            request.task_id,
        )

        # Build the ordered list of (provider, model) pairs to attempt.
        attempts: list[tuple[str, str]] = [(decision.provider_name, decision.model)]
        if not decision.is_explicit:
            for fb_provider in decision.fallback_chain:
                fb_model = _default_model_for(fb_provider)
                attempts.append((fb_provider, fb_model))

        last_error: LLMError | None = None

        for provider_name, model in attempts:
            adapter = self._router.get_adapter(provider_name)
            if adapter is None or not adapter.is_available():
                logger.debug("Skipping unavailable provider: %s", provider_name)
                if decision.is_explicit:
                    raise ProviderUnavailableError(
                        f"Requested provider '{provider_name}' is not available",
                        provider=provider_name,
                    )
                continue

            try:
                return await self._attempt_with_repair(
                    request=request,
                    adapter=adapter,
                    provider_name=provider_name,
                    model=model,
                )
            except (LLMAuthenticationError, LLMStructuredOutputError) as exc:
                # Auth errors and exhausted repair loops are terminal for this provider.
                last_error = exc
                if decision.is_explicit:
                    raise
                logger.warning(
                    "Provider %s failed terminally (%s), trying fallback",
                    provider_name,
                    type(exc).__name__,
                )
            except ProviderUnavailableError as exc:
                last_error = exc
                if decision.is_explicit:
                    raise
                logger.warning("Provider %s unavailable, trying fallback", provider_name)
            except (LLMRateLimitError, LLMTimeoutError) as exc:
                last_error = exc
                if decision.is_explicit:
                    raise
                logger.warning(
                    "Provider %s retriable error (%s), trying fallback",
                    provider_name,
                    type(exc).__name__,
                )

        # All providers exhausted.
        if last_error is not None:
            raise last_error
        raise ProviderUnavailableError("No LLM providers are available or configured")

    # ------------------------------------------------------------------
    # Available providers (for health checks etc.)
    # ------------------------------------------------------------------

    def available_providers(self) -> list[str]:
        """Return names of all currently available providers."""
        return self._router.available_providers()

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    async def _attempt_with_repair(
        self,
        request: GenerateRequest,
        adapter: ProviderAdapter,
        provider_name: str,
        model: str,
    ) -> GenerateResponse:
        """Try ``adapter.complete()`` with bounded retries and structured-output repair."""
        from backend.llm.schemas import LLMMessage

        base_messages = list(request.messages)
        if request.system_prompt:
            base_messages.insert(0, LLMMessage(role="system", content=request.system_prompt))

        messages = list(base_messages)
        raw: RawProviderResponse | None = None
        start_ms = int(time.monotonic() * 1000)

        for attempt in range(1, self._max_retries + 1):
            try:
                raw = await adapter.complete(
                    messages=messages,
                    model=_strip_prefix(model),
                    temperature=request.temperature,
                    max_tokens=request.max_tokens,
                    timeout=request.timeout,
                    response_format=request.response_format,
                )
            except (LLMRateLimitError, LLMTimeoutError) as exc:
                if attempt < self._max_retries:
                    logger.debug(
                        "Transient %s on attempt %d/%d for provider=%s, retrying",
                        type(exc).__name__,
                        attempt,
                        self._max_retries,
                        provider_name,
                    )
                    continue
                raise

            if request.response_format is None:
                # No structured output required — return immediately.
                break

            # Attempt Pydantic validation.
            parsed, errors = _validate_structured(raw.content, request.response_format)
            if parsed is not None:
                latency = int(time.monotonic() * 1000) - start_ms
                return GenerateResponse(
                    content=raw.content,
                    parsed=parsed,
                    provider=provider_name,
                    model=raw.model or model,
                    usage=raw.usage,
                    finish_reason=raw.finish_reason,
                    latency_ms=latency,
                )

            # Validation failed — build repair message.
            if attempt < self._max_retries:
                logger.debug(
                    "Structured output validation failed (attempt %d/%d) for provider=%s: %s",
                    attempt,
                    self._max_retries,
                    provider_name,
                    errors,
                )
                repair_msg = _build_repair_message(raw.content, errors or "unknown validation error")
                messages = list(base_messages) + [repair_msg]
            else:
                # Last attempt failed.
                raise LLMStructuredOutputError(
                    f"Structured output validation failed after {self._max_retries} attempts",
                    provider=provider_name,
                    validation_errors=errors,
                    raw_content=raw.content,
                )

        # Plain text path
        latency = int(time.monotonic() * 1000) - start_ms
        assert raw is not None
        return GenerateResponse(
            content=raw.content,
            parsed=None,
            provider=provider_name,
            model=raw.model or model,
            usage=raw.usage,
            finish_reason=raw.finish_reason,
            latency_ms=latency,
        )


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _validate_structured(
    content: str,
    schema: type[BaseModel],
) -> tuple[BaseModel | None, str | None]:
    """Try to parse ``content`` as JSON and validate against ``schema``.

    Returns ``(instance, None)`` on success, ``(None, error_string)`` on failure.
    """
    # Strip markdown code fences if the model wrapped the JSON.
    cleaned = content.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        # Drop first and last fence lines.
        inner = lines[1:] if lines[0].startswith("```") else lines
        if inner and inner[-1].strip().startswith("```"):
            inner = inner[:-1]
        cleaned = "\n".join(inner).strip()

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        return None, f"Invalid JSON: {exc}"

    try:
        instance = schema.model_validate(data)
        return instance, None
    except ValidationError as exc:
        # Return a concise, safe representation of the errors.
        return None, exc.json(indent=None)


def _build_repair_message(raw_content: str, errors: str) -> Any:
    """Build a user-role repair message for the next LLM attempt."""
    from backend.llm.schemas import LLMMessage  # local import to avoid circularity

    return LLMMessage(
        role="user",
        content=(
            f"Your previous response could not be validated.\n\n"
            f"Errors:\n{errors}\n\n"
            f"Your response was:\n{raw_content}\n\n"
            "Please respond again with ONLY valid JSON that corrects these errors."
        ),
    )


def _default_model_for(provider_name: str) -> str:
    """Return the default model string for a provider (with prefix)."""
    from backend.llm.router import _DEFAULT_MODELS  # noqa: PLC0415

    return _DEFAULT_MODELS.get(provider_name, provider_name)


def _strip_prefix(model: str) -> str:
    """Return just the model name without the provider prefix, for adapter calls.

    Adapters re-add their own prefix if needed.
    """
    if "/" in model:
        return model.split("/", 1)[1]
    return model
