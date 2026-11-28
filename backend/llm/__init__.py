"""LLM Gateway — public exports for the DEEPSLATE AI orchestration layer."""

from backend.llm.exceptions import (
    LLMAuthenticationError,
    LLMError,
    LLMRateLimitError,
    LLMStructuredOutputError,
    LLMTimeoutError,
    ProviderUnavailableError,
)
from backend.llm.gateway import LLMGateway
from backend.llm.schemas import GenerateRequest, GenerateResponse, LLMMessage, UsageInfo

__all__ = [
    "LLMGateway",
    "GenerateRequest",
    "GenerateResponse",
    "LLMMessage",
    "UsageInfo",
    "LLMError",
    "LLMAuthenticationError",
    "LLMRateLimitError",
    "LLMTimeoutError",
    "LLMStructuredOutputError",
    "ProviderUnavailableError",
]
