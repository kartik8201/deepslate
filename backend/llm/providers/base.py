"""Abstract base class for all LLM provider adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pydantic import BaseModel

from backend.llm.schemas import LLMMessage, RawProviderResponse


class ProviderAdapter(ABC):
    """Interface that every concrete provider adapter must implement.

    The gateway always calls ``is_available()`` before ``complete()``.
    If the provider is unavailable, the gateway skips it in the fallback
    chain rather than attempting a call that would immediately fail.
    """

    # Subclasses must set this to their canonical short name.
    provider_name: str = ""

    # -------------------------------------------------------------------
    # Availability
    # -------------------------------------------------------------------

    @abstractmethod
    def is_available(self) -> bool:
        """Return ``True`` if the provider is configured and reachable.

        For cloud providers this checks that the API key is set.
        For Ollama this checks that the base URL is configured (actual
        reachability is verified lazily on the first ``complete()`` call
        to avoid blocking startup).
        """

    # -------------------------------------------------------------------
    # Core generation
    # -------------------------------------------------------------------

    @abstractmethod
    async def complete(
        self,
        messages: list[LLMMessage],
        model: str,
        temperature: float,
        max_tokens: int,
        timeout: int,
        response_format: type[BaseModel] | None = None,
    ) -> RawProviderResponse:
        """Send a chat-completion request and return a normalised response.

        Args:
            messages: Conversation history (system + user turns).
            model: Provider-specific model identifier (e.g. ``"gemini-2.0-flash"``).
            temperature: Sampling temperature.
            max_tokens: Maximum completion tokens.
            timeout: Request timeout in seconds.
            response_format: Optional Pydantic class; when provided the
                adapter should attempt to constrain JSON output natively.
                The gateway performs final Pydantic validation and runs the
                repair loop, so the adapter should not raise on parse
                failures — it must return whatever the model produced.

        Raises:
            ProviderUnavailableError: Provider unreachable or not configured.
            LLMAuthenticationError: API key rejected.
            LLMRateLimitError: Quota / rate-limit hit.
            LLMTimeoutError: Request exceeded ``timeout``.
            LLMError: Any other provider-level error.
        """
