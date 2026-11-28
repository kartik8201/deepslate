"""Secret redaction utilities for tool audit logs and error reporting."""

from __future__ import annotations

import re
from typing import Any

REDACTED_PLACEHOLDER = "[REDACTED]"

_SENSITIVE_KEY_PARTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "access_key",
    "private_key",
    "authorization",
    "credential",
    "cookie",
    "session_id",
    "database_url",
)

# Inline patterns commonly found in error strings or command/config payloads.
_INLINE_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Bearer <token>
    re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE),
    # Common provider key prefixes (OpenAI/Groq/Google/GitHub/etc.)
    re.compile(r"\b(sk-[A-Za-z0-9_\-]{8,}|gsk_[A-Za-z0-9_\-]{8,}|AIza[A-Za-z0-9_\-]{8,}|ghp_[A-Za-z0-9]{8,})\b"),
    # key=value or password: value
    re.compile(
        r"((?:password|passwd|secret|token|api_key|apikey|authorization|database_url)\s*[=:]\s*)([^\s,;\"']+)",
        re.IGNORECASE,
    ),
)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.strip().lower()
    return any(part in lowered for part in _SENSITIVE_KEY_PARTS)


def redact_string(text: str) -> str:
    """Mask common secret patterns inside a plain string."""
    result = text
    # Bearer tokens
    result = _INLINE_SECRET_PATTERNS[0].sub(rf"\1{REDACTED_PLACEHOLDER}", result)
    # Provider key prefixes
    result = _INLINE_SECRET_PATTERNS[1].sub(REDACTED_PLACEHOLDER, result)
    # key=value / key: value
    result = _INLINE_SECRET_PATTERNS[2].sub(rf"\1{REDACTED_PLACEHOLDER}", result)
    return result


def redact_secrets(value: Any) -> Any:
    """Recursively redact sensitive keys and inline secret patterns from arbitrary data."""
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _is_sensitive_key(key_str):
                sanitized[key_str] = REDACTED_PLACEHOLDER
            else:
                sanitized[key_str] = redact_secrets(v)
        return sanitized
    if isinstance(value, list):
        return [redact_secrets(item) for item in value]
    if isinstance(value, tuple):
        return [redact_secrets(item) for item in value]
    if isinstance(value, str):
        return redact_string(value)
    return value
