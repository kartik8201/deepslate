"""Groq provider adapter using LiteLLM.

Structured output strategy:
  - When ``response_format`` is provided, we pass ``response_format={"type": "json_object"}``
    to Groq and inject a JSON-schema instruction into the system message.
  - Final Pydantic validation and repair loop are handled by the gateway.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import litellm
from litellm import acompletion

from backend.llm.exceptions import (
    LLMAuthenticationError,
    LLMError,
    LLMRateLimitError,
    LLMTimeoutError,
    ProviderUnavailableError,
)
from backend.llm.providers.base import ProviderAdapter
from backend.llm.schemas import LLMMessage, RawProviderResponse, UsageInfo

if TYPE_CHECKING:
    from pydantic import BaseModel

logger = logging.getLogger(__name__)

litellm.suppress_debug_info = True


class GroqAdapter(ProviderAdapter):
    """LiteLLM-backed adapter for Groq models."""

    provider_name = "groq"

    _LITELLM_PREFIX = "groq/"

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
                "Groq API key is not configured", provider=self.provider_name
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
            kwargs["response_format"] = {"type": "json_object"}

        try:
            response = await acompletion(**kwargs)
        except litellm.AuthenticationError as exc:
            raise LLMAuthenticationError(
                "Groq authentication failed — check GROQ_API_KEY",
                provider=self.provider_name,
            ) from exc
        except litellm.RateLimitError as exc:
            raise LLMRateLimitError(
                "Groq rate limit exceeded", provider=self.provider_name
            ) from exc
        except (litellm.Timeout, TimeoutError) as exc:
            raise LLMTimeoutError(
                f"Groq request timed out after {timeout}s", provider=self.provider_name
            ) from exc
        except (litellm.ServiceUnavailableError, litellm.APIConnectionError) as exc:
            raise ProviderUnavailableError(
                "Groq service unavailable", provider=self.provider_name
            ) from exc
        except Exception as exc:
            raise LLMError(
                f"Groq unexpected error: {type(exc).__name__}", provider=self.provider_name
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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_messages(
    messages: list[LLMMessage],
    response_format: type[BaseModel] | None,
) -> list[dict[str, str]]:
    """Build the LiteLLM message list, optionally injecting a JSON schema hint."""
    result = [{"role": m.role, "content": m.content} for m in messages]

    if response_format is not None:
        # Inject schema hint into the first system message (or prepend one).
        try:
            schema_str = response_format.model_json_schema().__str__()
            hint = f"\n\nRespond ONLY with valid JSON matching this schema:\n{schema_str}"
        except Exception:
            hint = "\n\nRespond ONLY with valid JSON."

        if result and result[0]["role"] == "system":
            result[0] = {**result[0], "content": result[0]["content"] + hint}
        else:
            result.insert(0, {"role": "system", "content": "You are a helpful assistant." + hint})

    return result


def _extract_usage(response: Any) -> UsageInfo:
    try:
        u = response.usage
        return UsageInfo(
            prompt_tokens=u.prompt_tokens or 0,
            completion_tokens=u.completion_tokens or 0,
            total_tokens=u.total_tokens or 0,
        )
    except Exception:
        return UsageInfo()
