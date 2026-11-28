"""Unit tests for ModelRouter and LLMGateway (routing, fallback, validation, retries)."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel, Field

from backend.config import Settings
from backend.llm.exceptions import (
    LLMAuthenticationError,
    LLMError,
    LLMRateLimitError,
    LLMStructuredOutputError,
    LLMTimeoutError,
    ProviderUnavailableError,
)
from backend.llm.gateway import LLMGateway
from backend.llm.providers.base import ProviderAdapter
from backend.llm.router import ModelRouter
from backend.llm.schemas import GenerateRequest, LLMMessage, RawProviderResponse, UsageInfo


class PlanOutput(BaseModel):
    title: str = Field(min_length=1)
    steps: list[str] = Field(min_length=1)


class FakeAdapter(ProviderAdapter):
    """Configurable in-memory ProviderAdapter for testing."""

    def __init__(
        self,
        provider_name: str,
        available: bool = True,
        side_effects: list[Any] | None = None,
    ) -> None:
        self.provider_name = provider_name
        self._available = available
        self._side_effects = list(side_effects or [])
        self.calls: list[dict[str, Any]] = []

    def is_available(self) -> bool:
        return self._available

    async def complete(
        self,
        messages: list[LLMMessage],
        model: str,
        temperature: float,
        max_tokens: int,
        timeout: int,
        response_format: type[BaseModel] | None = None,
    ) -> RawProviderResponse:
        self.calls.append(
            {
                "messages": messages,
                "model": model,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "timeout": timeout,
                "response_format": response_format,
            }
        )
        if not self._side_effects:
            return RawProviderResponse(
                content="ok",
                usage=UsageInfo(prompt_tokens=5, completion_tokens=5, total_tokens=10),
                finish_reason="stop",
                model=f"{self.provider_name}/{model}",
            )
        effect = self._side_effects.pop(0)
        if isinstance(effect, Exception):
            raise effect
        return effect


# ---------------------------------------------------------------------------
# Routing tests
# ---------------------------------------------------------------------------


class TestModelRouter:
    def test_agent_default_routing_and_fallback_chain(self) -> None:
        adapters = {
            "gemini": FakeAdapter("gemini", available=True),
            "groq": FakeAdapter("groq", available=True),
            "ollama": FakeAdapter("ollama", available=True),
        }
        router = ModelRouter(adapters=adapters)

        decision = router.resolve(model=None, agent_name="planner")
        assert decision.provider_name == "gemini"
        assert decision.is_explicit is False
        assert decision.fallback_chain == ["groq", "ollama"]

        dev_decision = router.resolve(model=None, agent_name="developer")
        assert dev_decision.provider_name == "groq"
        assert dev_decision.fallback_chain == ["gemini", "ollama"]

    def test_configurable_default_provider(self) -> None:
        adapters = {
            "gemini": FakeAdapter("gemini", available=True),
            "groq": FakeAdapter("groq", available=True),
            "ollama": FakeAdapter("ollama", available=True),
        }
        router = ModelRouter(adapters=adapters, default_provider="ollama")

        decision = router.resolve(model=None, agent_name=None)
        assert decision.provider_name == "ollama"
        assert decision.is_explicit is False
        assert decision.fallback_chain == ["gemini", "groq"]

    def test_explicit_provider_disables_fallback(self) -> None:
        adapters = {
            "gemini": FakeAdapter("gemini", available=True),
            "groq": FakeAdapter("groq", available=True),
            "ollama": FakeAdapter("ollama", available=True),
        }
        router = ModelRouter(adapters=adapters)

        d1 = router.resolve(model="groq/llama-3.3-70b-versatile", agent_name="planner")
        assert d1.provider_name == "groq"
        assert d1.is_explicit is True
        assert d1.fallback_chain == []

        d2 = router.resolve(model=None, agent_name="planner", provider="ollama")
        assert d2.provider_name == "ollama"
        assert d2.model == "ollama/qwen2.5-coder:7b"
        assert d2.is_explicit is True
        assert d2.fallback_chain == []

    def test_conflicting_provider_and_model_raises(self) -> None:
        router = ModelRouter(adapters={"gemini": FakeAdapter("gemini")})
        with pytest.raises(ValueError):
            router.resolve(model="groq/llama-3.3-70b-versatile", agent_name=None, provider="gemini")


# ---------------------------------------------------------------------------
# Gateway tests
# ---------------------------------------------------------------------------


class TestLLMGateway:
    def test_from_settings_reuses_config(self) -> None:
        settings = Settings(
            jwt_secret_key="a" * 32,
            gemini_api_key="gem-key",
            groq_api_key=None,
            ollama_base_url="http://localhost:11434",
            max_operation_retries=4,
        )
        gateway = LLMGateway.from_settings(settings)
        assert gateway.available_providers() == ["gemini", "ollama"]
        assert gateway._max_retries == 4

    async def test_system_prompt_prepended(self) -> None:
        gemini = FakeAdapter("gemini", available=True)
        gateway = LLMGateway(router=ModelRouter({"gemini": gemini}), max_retries=2)

        resp = await gateway.generate(
            GenerateRequest(
                system_prompt="You are an architect.",
                messages=[LLMMessage(role="user", content="Design API")],
                agent_name="architect",
            )
        )
        assert resp.content == "ok"
        sent_messages = gemini.calls[0]["messages"]
        assert sent_messages[0].role == "system"
        assert sent_messages[0].content == "You are an architect."
        assert sent_messages[1].role == "user"

    async def test_fallback_when_primary_unavailable_or_fails(self) -> None:
        gemini = FakeAdapter("gemini", available=False)
        groq = FakeAdapter(
            "groq",
            available=True,
            side_effects=[LLMRateLimitError("429", provider="groq")] * 2,
        )
        ollama = FakeAdapter(
            "ollama",
            available=True,
            side_effects=[RawProviderResponse(content="from ollama", model="ollama/qwen2.5-coder:7b")],
        )
        gateway = LLMGateway(
            router=ModelRouter({"gemini": gemini, "groq": groq, "ollama": ollama}),
            max_retries=2,
        )

        resp = await gateway.generate(
            GenerateRequest(
                messages=[LLMMessage(role="user", content="Hello")],
                agent_name="planner",
            )
        )
        assert resp.provider == "ollama"
        assert resp.content == "from ollama"
        assert len(gemini.calls) == 0
        assert len(groq.calls) == 2
        assert len(ollama.calls) == 1

    async def test_explicit_provider_never_silently_switches(self) -> None:
        gemini = FakeAdapter(
            "gemini",
            available=True,
            side_effects=[LLMAuthenticationError("bad key", provider="gemini")],
        )
        groq = FakeAdapter("groq", available=True)
        gateway = LLMGateway(
            router=ModelRouter({"gemini": gemini, "groq": groq}),
            max_retries=3,
        )

        with pytest.raises(LLMAuthenticationError):
            await gateway.generate(
                GenerateRequest(
                    messages=[LLMMessage(role="user", content="Hi")],
                    provider="gemini",
                )
            )
        assert len(gemini.calls) == 1
        assert len(groq.calls) == 0

    async def test_explicit_unavailable_provider_raises_immediately(self) -> None:
        gemini = FakeAdapter("gemini", available=False)
        groq = FakeAdapter("groq", available=True)
        gateway = LLMGateway(
            router=ModelRouter({"gemini": gemini, "groq": groq}),
            max_retries=3,
        )

        with pytest.raises(ProviderUnavailableError):
            await gateway.generate(
                GenerateRequest(
                    messages=[LLMMessage(role="user", content="Hi")],
                    model="gemini/gemini-2.0-flash",
                )
            )
        assert len(groq.calls) == 0

    async def test_structured_output_repair_loop_succeeds_on_retry(self) -> None:
        gemini = FakeAdapter(
            "gemini",
            available=True,
            side_effects=[
                RawProviderResponse(content="{not valid json"),
                RawProviderResponse(content='{"title": "", "steps": []}'),
                RawProviderResponse(content='```json\n{"title": "MVP", "steps": ["step 1"]}\n```'),
            ],
        )
        gateway = LLMGateway(router=ModelRouter({"gemini": gemini}), max_retries=3)

        resp = await gateway.generate(
            GenerateRequest(
                messages=[LLMMessage(role="user", content="Make a plan")],
                provider="gemini",
                response_format=PlanOutput,
            )
        )

        assert isinstance(resp.parsed, PlanOutput)
        assert resp.parsed.title == "MVP"
        assert resp.parsed.steps == ["step 1"]
        assert len(gemini.calls) == 3
        # Verify repair prompt was appended on retries
        assert "Errors:" in gemini.calls[1]["messages"][-1].content
        assert "Errors:" in gemini.calls[2]["messages"][-1].content

    async def test_structured_output_exhausts_retry_limit(self) -> None:
        gemini = FakeAdapter(
            "gemini",
            available=True,
            side_effects=[
                RawProviderResponse(content="bad json 1"),
                RawProviderResponse(content="bad json 2"),
            ],
        )
        gateway = LLMGateway(router=ModelRouter({"gemini": gemini}), max_retries=2)

        with pytest.raises(LLMStructuredOutputError) as exc_info:
            await gateway.generate(
                GenerateRequest(
                    messages=[LLMMessage(role="user", content="Plan")],
                    provider="gemini",
                    response_format=PlanOutput,
                )
            )
        assert len(gemini.calls) == 2
        assert exc_info.value.raw_content == "bad json 2"

    async def test_timeout_retries_up_to_limit_then_raises(self) -> None:
        gemini = FakeAdapter(
            "gemini",
            available=True,
            side_effects=[LLMTimeoutError("timeout", provider="gemini")] * 3,
        )
        gateway = LLMGateway(router=ModelRouter({"gemini": gemini}), max_retries=3)

        with pytest.raises(LLMTimeoutError):
            await gateway.generate(
                GenerateRequest(
                    messages=[LLMMessage(role="user", content="Hi")],
                    provider="gemini",
                    timeout=5,
                )
            )
        assert len(gemini.calls) == 3
