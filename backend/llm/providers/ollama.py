"""Ollama provider adapter using LiteLLM.

Structured output strategy:
  - Ollama does not reliably support JSON-schema-constrained generation in
    all versions, so structured output is enforced via system-prompt
    injection.  The gateway performs final Pydantic validation.
  - LiteLLM's ``ollama/`` prefix routes requests to the configured
    ``OLLAMA_BASE_URL``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import litellm
from litellm import acompletion

from backend.llm.exceptions import (
    LLMError,
    LLMTimeoutError,
    ProviderUnavailableError,
)
from backend.llm.providers.base import ProviderAdapter
from backend.llm.schemas import LLMMessage, RawProviderResponse, UsageInfo

if TYPE_CHECKING:
    from pydantic import BaseModel

logger = logging.getLogger(__name__)

litellm.suppress_debug_info = True


class OllamaAdapter(ProviderAdapter):
    """LiteLLM-backed adapter for Ollama (local) models."""

    provider_name = "ollama"

    _LITELLM_PREFIX = "ollama/"

    def __init__(self, base_url: str) -> None:
        self._base_url = base_url.rstrip("/")

    # ------------------------------------------------------------------
    # Availability
    # ------------------------------------------------------------------

    def is_available(self) -> bool:
        """Return True when a base URL is configured (non-empty)."""
        return bool(self._base_url)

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
        if not self._base_url:
            raise ProviderUnavailableError(
                "Ollama base URL is not configured", provider=self.provider_name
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
            "api_base": self._base_url,
        }

        if response_format is not None:
            # Request JSON output mode where Ollama supports it.
            kwargs["format"] = "json"

        try:
            response = await acompletion(**kwargs)
        except (litellm.Timeout, TimeoutError) as exc:
            raise LLMTimeoutError(
                f"Ollama request timed out after {timeout}s", provider=self.provider_name
            ) from exc
        except (litellm.ServiceUnavailableError, litellm.APIConnectionError) as exc:
            raise ProviderUnavailableError(
                "Ollama service unreachable — is Ollama running?", provider=self.provider_name
            ) from exc
        except Exception as exc:
            # Treat connection errors as unavailable.
            msg = str(exc)
            if any(kw in msg.lower() for kw in ("connection", "refused", "unreachable", "resolve")):
                raise ProviderUnavailableError(
                    "Ollama service unreachable — is Ollama running?", provider=self.provider_name
                ) from exc
            raise LLMError(
                f"Ollama unexpected error: {type(exc).__name__}", provider=self.provider_name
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
    """Build the message list, injecting a JSON schema hint for Ollama."""
    result = [{"role": m.role, "content": m.content} for m in messages]

    if response_format is not None:
        try:
            schema_str = str(response_format.model_json_schema())
            hint = (
                f"\n\nYou MUST respond ONLY with valid JSON that matches this schema "
                f"(no markdown, no explanation):\n{schema_str}"
            )
        except Exception:
            hint = "\n\nYou MUST respond ONLY with valid JSON (no markdown, no explanation)."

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
