"""Model router — maps agent names and model preferences to provider + model strings.

Routing rules (in priority order):
1. If ``request.model`` is an explicit fully-qualified LiteLLM model string
   (contains ``/``), use it directly with its implied provider.
2. If ``request.agent_name`` has a default entry in the routing table, use
   that provider's default model (unless overridden by ``request.model``).
3. Fall back to the globally configured default provider.

Fallback chain:
  Each provider has an ordered fallback list.  When the primary provider is
  unavailable or raises a retriable error the router walks the chain.
  Explicit model selection (rule 1) disables fallback — agents that ask for
  a specific model must handle the error themselves.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from backend.llm.providers.base import ProviderAdapter

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Routing table
# ---------------------------------------------------------------------------

# Default model per provider (LiteLLM-prefixed)
_DEFAULT_MODELS: dict[str, str] = {
    "gemini": "gemini/gemini-2.0-flash",
    "groq": "groq/llama-3.3-70b-versatile",
    "ollama": "ollama/qwen2.5-coder:7b",
}

# Preferred provider per agent (from ARCHITECTURE §5.3)
_AGENT_DEFAULT_PROVIDER: dict[str, str] = {
    "planner": "gemini",
    "architect": "gemini",
    "developer": "groq",
    "tester": "groq",
    "debugger": "gemini",
    "reviewer": "gemini",
}

# Global fallback order (tried in sequence when primary is unavailable)
_GLOBAL_FALLBACK_ORDER: list[str] = ["gemini", "groq", "ollama"]


@dataclass
class RoutingDecision:
    """Result of ``ModelRouter.resolve()``."""

    provider_name: str
    model: str
    is_explicit: bool
    """True when the caller requested a specific model — disables automatic fallback."""

    fallback_chain: list[str]
    """Ordered list of provider names to try after the primary fails.
    Empty when ``is_explicit=True``."""


class ModelRouter:
    """Stateless router that maps a request to a primary provider + fallback chain."""

    def __init__(
        self,
        adapters: dict[str, ProviderAdapter],
        default_provider: str | None = None,
    ) -> None:
        """
        Args:
            adapters: Mapping of provider name → adapter instance.
                      Only available providers (``is_available() == True``) are
                      included in fallback chains.
            default_provider: Optional configurable default provider name
                      (used when neither ``provider``, ``model``, nor
                      ``agent_name`` specifies one).
        """
        self._adapters = adapters
        self._default_provider = default_provider

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def resolve(
        self,
        model: str | None,
        agent_name: str | None,
        provider: str | None = None,
    ) -> RoutingDecision:
        """Return the routing decision for a generate request.

        Args:
            model: Caller-supplied model string (may be ``None``).
            agent_name: Logical agent name (may be ``None``).
            provider: Explicit provider name (may be ``None``). When supplied,
                automatic fallback to other providers is disabled.

        Returns:
            A ``RoutingDecision`` with provider, model, and fallback chain.
        """
        if provider is not None:
            if model and "/" in model:
                model_provider = model.split("/", 1)[0]
                if model_provider != provider:
                    raise ValueError(
                        f"Conflicting provider '{provider}' and model '{model}'"
                    )
                resolved_model = model
            elif model:
                resolved_model = f"{provider}/{model}"
            else:
                resolved_model = _DEFAULT_MODELS.get(provider, provider)

            return RoutingDecision(
                provider_name=provider,
                model=resolved_model,
                is_explicit=True,
                fallback_chain=[],
            )

        if model and "/" in model:
            # Fully-qualified model string — explicit selection, no fallback.
            provider_name = model.split("/", 1)[0]
            return RoutingDecision(
                provider_name=provider_name,
                model=model,
                is_explicit=True,
                fallback_chain=[],
            )

        # Determine primary provider from agent defaults or configurable/global default.
        if agent_name and agent_name in _AGENT_DEFAULT_PROVIDER:
            primary_provider = _AGENT_DEFAULT_PROVIDER[agent_name]
        elif self._default_provider and self._default_provider in self._adapters:
            primary_provider = self._default_provider
        else:
            primary_provider = self._first_available_provider()

        # Allow a bare model override (no slash) — keep the agent's provider.
        resolved_model = (
            f"{primary_provider}/{model}" if model else _DEFAULT_MODELS.get(primary_provider, "")
        )

        fallback_chain = self._fallback_chain(primary_provider)

        return RoutingDecision(
            provider_name=primary_provider,
            model=resolved_model,
            is_explicit=False,
            fallback_chain=fallback_chain,
        )

    def get_adapter(self, provider_name: str) -> ProviderAdapter | None:
        """Return the adapter for ``provider_name``, or ``None``."""
        return self._adapters.get(provider_name)

    def available_providers(self) -> list[str]:
        """Return names of all currently available providers."""
        return [name for name, adapter in self._adapters.items() if adapter.is_available()]

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _first_available_provider(self) -> str:
        for name in _GLOBAL_FALLBACK_ORDER:
            adapter = self._adapters.get(name)
            if adapter and adapter.is_available():
                return name
        # No provider available — return gemini as placeholder; gateway will raise.
        return "gemini"

    def _fallback_chain(self, primary: str) -> list[str]:
        """Return providers to try after ``primary`` fails, in preference order."""
        chain = []
        for name in _GLOBAL_FALLBACK_ORDER:
            if name == primary:
                continue
            adapter = self._adapters.get(name)
            if adapter and adapter.is_available():
                chain.append(name)
        return chain
