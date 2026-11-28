"""Custom exceptions for the LLM Gateway layer.

All exceptions carry a human-readable message safe to log (no API keys).
"""

from __future__ import annotations


class LLMError(Exception):
    """Base class for all LLM Gateway errors."""

    def __init__(self, message: str, provider: str | None = None) -> None:
        super().__init__(message)
        self.provider = provider
        self.message = message

    def __str__(self) -> str:  # pragma: no cover
        prefix = f"[{self.provider}] " if self.provider else ""
        return f"{prefix}{self.message}"


class ProviderUnavailableError(LLMError):
    """Raised when the provider cannot be reached or is not configured.

    Covers: missing API key, Ollama not running, network unreachable.
    """


class LLMAuthenticationError(LLMError):
    """Raised when the provider rejects the API key.

    The key itself is NEVER included in the message.
    """


class LLMRateLimitError(LLMError):
    """Raised when the provider returns a rate-limit or quota response."""

    def __init__(
        self,
        message: str,
        provider: str | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message, provider)
        self.retry_after_seconds = retry_after_seconds


class LLMTimeoutError(LLMError):
    """Raised when the provider does not respond within the configured timeout."""


class LLMStructuredOutputError(LLMError):
    """Raised after all retry attempts fail to produce a valid structured output.

    ``validation_errors`` contains the last Pydantic error string (safe to log).
    ``raw_content`` contains the last raw LLM response string.
    """

    def __init__(
        self,
        message: str,
        provider: str | None = None,
        validation_errors: str | None = None,
        raw_content: str | None = None,
    ) -> None:
        super().__init__(message, provider)
        self.validation_errors = validation_errors
        self.raw_content = raw_content
