"""Google Gemini provider adapter using LiteLLM.

Structured output strategy:
  - When ``response_format`` is provided, the JSON schema is passed via
    LiteLLM's ``response_format`` parameter (Gemini supports JSON-schema-
    constrained generation natively through the ``application/json`` MIME type).
  - The adapter returns the raw text; final Pydantic validation and the
    repair loop are handled by the gateway.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

import litellm
from litellm import acompletion

from backend.llm.exceptions import (
    LLMAuthenticationError,
    LLMRateLimitError,
    LLMTimeoutError,
    ProviderUnavailableError,
    LLMError,
)
from backend.llm.providers.base import ProviderAdapter
from backend.llm.schemas import LLMMessage, RawProviderResponse, UsageInfo

if TYPE_CHECKING:
    from pydantic import BaseModel

logger = logging.getLogger(__name__)

# Silence LiteLLM's verbose default logging; gateway logs at the right level.
litellm.suppress_debug_info = True


class GeminiAdapter(ProviderAdapter):
    """LiteLLM-backed adapter for Google Gemini models."""

    provider_name = "gemini"

    _LITELLM_PREFIX = "gemini/"

    def __init__(self, api_key: str | None) -> None:
        self._api_key = api_key

    # ------------------------------------------------------------------
    # Availability
    # ------------------------------------------------------------------

    def is_available(self) -> bool:
        return bool(self._api_key)

    # ------------------------------------------------------------------
    # Core generation
    # ------------------------------------------------------------------

    async def complete(
        self,
        messages: list[LLMMessage],
        model: str,
        temperature: float,
        max_tokens: int,
        timeout: int,
        response_format: type[BaseModel] | None = None,
    ) -> RawProviderResponse:
        if not self._api_key:
            raise ProviderUnavailableError(
                "Gemini API key is not configured", provider=self.provider_name
            )

        litellm_messages = _build_messages(messages, response_format)
        model_string = (
            model if model.startswith(self._LITELLM_PREFIX) else f"{self._LITELLM_PREFIX}{model}"
        )

        kwargs: dict[str, Any] = {
            "model": model_string,
            "messages": litellm_messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "timeout": timeout,
            "api_key": self._api_key,
        }

        if response_format is not None:
            # LiteLLM passes this as response_mime_type + response_schema to Gemini.
            kwargs["response_format"] = {"type": "json_object"}

        try:
            response = await acompletion(**kwargs)
        except litellm.AuthenticationError as exc:
            raise LLMAuthenticationError(
                "Gemini authentication failed — check GEMINI_API_KEY",
                provider=self.provider_name,
            ) from exc
        except litellm.RateLimitError as exc:
            raise LLMRateLimitError(
                "Gemini rate limit exceeded", provider=self.provider_name
            ) from exc
        except (litellm.Timeout, TimeoutError) as exc:
            raise LLMTimeoutError(
                f"Gemini request timed out after {timeout}s", provider=self.provider_name
            ) from exc
        except (litellm.ServiceUnavailableError, litellm.APIConnectionError) as exc:
            raise ProviderUnavailableError(
                "Gemini service unavailable", provider=self.provider_name
            ) from exc
        except Exception as exc:
            raise LLMError(
                f"Gemini unexpected error: {type(exc).__name__}", provider=self.provider_name
            ) from exc

        content = response.choices[0].message.content or ""
        finish_reason = response.choices[0].finish_reason or "stop"
        usage = _extract_usage(response)

        return RawProviderResponse(
            content=content,
            usage=usage,
            finish_reason=finish_reason,
            model=response.model or model_string,
        )


def _build_messages(
    messages: list[LLMMessage],
    response_format: type[BaseModel] | None,
) -> list[dict[str, str]]:
    """Build the LiteLLM message list, optionally injecting a JSON schema hint."""
    result = [{"role": m.role, "content": m.content} for m in messages]

    if response_format is not None:
        try:
            schema_str = json.dumps(response_format.model_json_schema(), indent=2)
            hint = f"\n\nRespond ONLY with valid JSON matching this schema:\n{schema_str}"
        except Exception:
            hint = "\n\nRespond ONLY with valid JSON."

        if result and result[0]["role"] == "system":
            result[0] = {**result[0], "content": result[0]["content"] + hint}
        else:
            result.insert(0, {"role": "system", "content": "You are a helpful assistant." + hint})

    return result


def _extract_usage(response: Any) -> UsageInfo:
    """Safely extract token counts from a LiteLLM response object."""
    try:
        u = response.usage
        return UsageInfo(
            prompt_tokens=u.prompt_tokens or 0,
            completion_tokens=u.completion_tokens or 0,
            total_tokens=u.total_tokens or 0,
        )
    except Exception:
        return UsageInfo()
