"""Unit tests for Gemini, Groq, and Ollama provider adapters (mocked LiteLLM)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import litellm
import pytest
from pydantic import BaseModel

from backend.llm.exceptions import (
    LLMAuthenticationError,
    LLMError,
    LLMRateLimitError,
    LLMTimeoutError,
    ProviderUnavailableError,
)
from backend.llm.providers import gemini as gemini_mod
from backend.llm.providers import groq as groq_mod
from backend.llm.providers import ollama as ollama_mod
from backend.llm.providers.gemini import GeminiAdapter
from backend.llm.providers.groq import GroqAdapter
from backend.llm.providers.ollama import OllamaAdapter
from backend.llm.schemas import LLMMessage


class SamplePlan(BaseModel):
    title: str
    steps: list[str]


def _make_litellm_response(
    content: str = "hello",
    model: str = "test-model",
    finish_reason: str = "stop",
    prompt_tokens: int = 10,
    completion_tokens: int = 5,
    total_tokens: int = 15,
) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content),
                finish_reason=finish_reason,
            )
        ],
        model=model,
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
        ),
    )


# ---------------------------------------------------------------------------
# GeminiAdapter
# ---------------------------------------------------------------------------


class TestGeminiAdapter:
    def test_is_available_reflects_api_key(self) -> None:
        assert GeminiAdapter(api_key=None).is_available() is False
        assert GeminiAdapter(api_key="").is_available() is False
        assert GeminiAdapter(api_key="secret-key").is_available() is True

    async def test_complete_success_and_usage(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mock_acompletion = AsyncMock(
            return_value=_make_litellm_response(
                content='{"title": "Test", "steps": ["a"]}',
                model="gemini/gemini-2.0-flash",
            )
        )
        monkeypatch.setattr(gemini_mod, "acompletion", mock_acompletion)

        adapter = GeminiAdapter(api_key="gem-secret-123")
        resp = await adapter.complete(
            messages=[LLMMessage(role="user", content="Build an app")],
            model="gemini-2.0-flash",
            temperature=0.2,
            max_tokens=1024,
            timeout=30,
            response_format=SamplePlan,
        )

        assert resp.content == '{"title": "Test", "steps": ["a"]}'
        assert resp.model == "gemini/gemini-2.0-flash"
        assert resp.usage.total_tokens == 15
        call_kwargs = mock_acompletion.call_args.kwargs
        assert call_kwargs["model"] == "gemini/gemini-2.0-flash"
        assert call_kwargs["api_key"] == "gem-secret-123"
        assert call_kwargs["response_format"] == {"type": "json_object"}
        assert call_kwargs["messages"][0]["role"] == "system"
        assert "SamplePlan" in call_kwargs["messages"][0]["content"] or "title" in call_kwargs["messages"][0]["content"]

    async def test_authentication_error_hides_api_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        secret = "AIzaSySuperSecretKeyValue"
        mock_acompletion = AsyncMock(
            side_effect=litellm.AuthenticationError(
                message=f"Invalid key {secret}",
                llm_provider="gemini",
                model="gemini/gemini-2.0-flash",
            )
        )
        monkeypatch.setattr(gemini_mod, "acompletion", mock_acompletion)

        adapter = GeminiAdapter(api_key=secret)
        with pytest.raises(LLMAuthenticationError) as exc_info:
            await adapter.complete(
                messages=[LLMMessage(role="user", content="hi")],
                model="gemini-2.0-flash",
                temperature=0.3,
                max_tokens=100,
                timeout=10,
            )
        assert secret not in str(exc_info.value)

    async def test_timeout_and_rate_limit_and_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = GeminiAdapter(api_key="key")

        monkeypatch.setattr(
            gemini_mod,
            "acompletion",
            AsyncMock(
                side_effect=litellm.Timeout(
                    message="timed out", model="gemini/gemini-2.0-flash", llm_provider="gemini"
                )
            ),
        )
        with pytest.raises(LLMTimeoutError):
            await adapter.complete(
                messages=[LLMMessage(role="user", content="hi")],
                model="gemini-2.0-flash",
                temperature=0.3,
                max_tokens=100,
                timeout=5,
            )

        monkeypatch.setattr(
            gemini_mod,
            "acompletion",
            AsyncMock(
                side_effect=litellm.RateLimitError(
                    message="quota", model="gemini/gemini-2.0-flash", llm_provider="gemini"
                )
            ),
        )
        with pytest.raises(LLMRateLimitError):
            await adapter.complete(
                messages=[LLMMessage(role="user", content="hi")],
                model="gemini-2.0-flash",
                temperature=0.3,
                max_tokens=100,
                timeout=5,
            )

        monkeypatch.setattr(
            gemini_mod,
            "acompletion",
            AsyncMock(
                side_effect=litellm.ServiceUnavailableError(
                    message="down", model="gemini/gemini-2.0-flash", llm_provider="gemini"
                )
            ),
        )
        with pytest.raises(ProviderUnavailableError):
            await adapter.complete(
                messages=[LLMMessage(role="user", content="hi")],
                model="gemini-2.0-flash",
                temperature=0.3,
                max_tokens=100,
                timeout=5,
            )


# ---------------------------------------------------------------------------
# GroqAdapter
# ---------------------------------------------------------------------------


class TestGroqAdapter:
    def test_is_available_reflects_api_key(self) -> None:
        assert GroqAdapter(api_key=None).is_available() is False
        assert GroqAdapter(api_key="gsk_test").is_available() is True

    async def test_complete_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mock_acompletion = AsyncMock(
            return_value=_make_litellm_response(
                content="def hello(): pass",
                model="groq/llama-3.3-70b-versatile",
            )
        )
        monkeypatch.setattr(groq_mod, "acompletion", mock_acompletion)

        adapter = GroqAdapter(api_key="gsk_secret")
        resp = await adapter.complete(
            messages=[LLMMessage(role="user", content="Write hello")],
            model="llama-3.3-70b-versatile",
            temperature=0.1,
            max_tokens=512,
            timeout=20,
        )

        assert resp.content == "def hello(): pass"
        assert mock_acompletion.call_args.kwargs["model"] == "groq/llama-3.3-70b-versatile"

    async def test_authentication_error_hides_api_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        secret = "gsk_super_secret_token"
        monkeypatch.setattr(
            groq_mod,
            "acompletion",
            AsyncMock(
                side_effect=litellm.AuthenticationError(
                    message=f"Bad key {secret}",
                    llm_provider="groq",
                    model="groq/llama-3.3-70b-versatile",
                )
            ),
        )
        adapter = GroqAdapter(api_key=secret)
        with pytest.raises(LLMAuthenticationError) as exc_info:
            await adapter.complete(
                messages=[LLMMessage(role="user", content="hi")],
                model="llama-3.3-70b-versatile",
                temperature=0.1,
                max_tokens=100,
                timeout=10,
            )
        assert secret not in str(exc_info.value)


# ---------------------------------------------------------------------------
# OllamaAdapter
# ---------------------------------------------------------------------------


class TestOllamaAdapter:
    def test_is_available_reflects_base_url(self) -> None:
        assert OllamaAdapter(base_url="").is_available() is False
        assert OllamaAdapter(base_url="http://localhost:11434").is_available() is True

    async def test_complete_structured_sets_json_format_and_api_base(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mock_acompletion = AsyncMock(
            return_value=_make_litellm_response(
                content='{"title": "Local", "steps": ["run"]}',
                model="ollama/qwen2.5-coder:7b",
            )
        )
        monkeypatch.setattr(ollama_mod, "acompletion", mock_acompletion)

        adapter = OllamaAdapter(base_url="http://localhost:11434/")
        resp = await adapter.complete(
            messages=[LLMMessage(role="user", content="Plan")],
            model="qwen2.5-coder:7b",
            temperature=0.2,
            max_tokens=2048,
            timeout=60,
            response_format=SamplePlan,
        )

        assert resp.model == "ollama/qwen2.5-coder:7b"
        kwargs = mock_acompletion.call_args.kwargs
        assert kwargs["api_base"] == "http://localhost:11434"
        assert kwargs["format"] == "json"

    async def test_connection_error_maps_to_provider_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            ollama_mod,
            "acompletion",
            AsyncMock(side_effect=ConnectionError("Connection refused")),
        )
        adapter = OllamaAdapter(base_url="http://localhost:11434")
        with pytest.raises(ProviderUnavailableError):
            await adapter.complete(
                messages=[LLMMessage(role="user", content="hi")],
                model="qwen2.5-coder:7b",
                temperature=0.2,
                max_tokens=100,
                timeout=5,
            )

    async def test_timeout_error_maps_to_llm_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            ollama_mod,
            "acompletion",
            AsyncMock(side_effect=TimeoutError("timed out")),
        )
        adapter = OllamaAdapter(base_url="http://localhost:11434")
        with pytest.raises(LLMTimeoutError):
            await adapter.complete(
                messages=[LLMMessage(role="user", content="hi")],
                model="qwen2.5-coder:7b",
                temperature=0.2,
                max_tokens=100,
                timeout=5,
            )

    async def test_unexpected_error_maps_to_llm_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            ollama_mod,
            "acompletion",
            AsyncMock(side_effect=RuntimeError("unexpected")),
        )
        adapter = OllamaAdapter(base_url="http://localhost:11434")
        with pytest.raises(LLMError):
            await adapter.complete(
                messages=[LLMMessage(role="user", content="hi")],
                model="qwen2.5-coder:7b",
                temperature=0.2,
                max_tokens=100,
                timeout=5,
            )
