"""
Single place that turns configuration into an LLMProvider (LLM.md §1).

Scans choose their provider per run (FEATURES.md F4): Demo-mode scans always get
the offline mock so no model-written code can reach the host; every other scan
gets the configured provider. Nothing here mutates global settings.
"""
from __future__ import annotations

import os
from typing import Any

from app.core.config import settings
from app.llm.provider import LLMProvider
from app.llm.providers.mock_provider import MockLLMProvider

OFFLINE_PROVIDERS = frozenset({"mock", "replay"})


def build_provider(name: str | None = None, *, emitter: Any = None) -> LLMProvider:
    """Build the provider called `name` (defaults to settings.llm_provider)."""
    name = (name or settings.llm_provider or "mock").lower()
    if name == "anthropic":
        if not settings.llm_api_key.strip():
            raise ValueError("LLM_PROVIDER=anthropic requires LLM_API_KEY.")
        from app.llm.providers.anthropic_provider import AnthropicProvider

        return AnthropicProvider(api_key=settings.llm_api_key, model_id=settings.llm_model_id)
    if name == "deepseek":
        key = (settings.deepseek_api_key or os.environ.get("DEEPSEEK_API_KEY") or "").strip()
        if not key:
            raise ValueError("LLM_PROVIDER=deepseek requires DEEPSEEK_API_KEY.")
        from app.llm.providers.deepseek_provider import DeepSeekProvider

        return DeepSeekProvider(
            api_key=key,
            model_id=settings.deepseek_model,
            base_url=settings.deepseek_base_url,
        )
    if name == "ollama":
        from app.llm.providers.ollama_provider import OllamaProvider

        return OllamaProvider(base_url=settings.ollama_url, model_id=settings.ollama_model)
    return MockLLMProvider()


def build_fallback_provider(primary: str | None = None, *, emitter: Any = None) -> LLMProvider:
    """
    Build a FallbackProvider ordered by primary + settings.llm_fallback_chain.
    External cloud providers (deepseek/anthropic) are only included when configured
    (and opted-in for deepseek).
    """
    from app.llm.providers.fallback_provider import FallbackProvider

    raw_chain = [p.strip().lower() for p in (settings.llm_fallback_chain or "").split(",") if p.strip()]
    first = (primary or settings.llm_provider or "mock").lower()
    if first in OFFLINE_PROVIDERS:
        return MockLLMProvider()

    order: list[str] = []
    for item in [first, *raw_chain]:
        if item not in order:
            order.append(item)
    if "mock" not in order:
        order.append("mock")

    providers: list[LLMProvider] = []
    for name in order:
        if name == "deepseek":
            key = (settings.deepseek_api_key or os.environ.get("DEEPSEEK_API_KEY") or "").strip()
            if not (key and settings.deepseek_opt_in):
                continue
        if name == "anthropic" and not settings.llm_api_key.strip():
            continue
        try:
            providers.append(build_provider(name))
        except Exception:
            continue

    if not providers:
        return MockLLMProvider()
    if len(providers) == 1:
        return providers[0]
    return FallbackProvider(providers=providers, emitter=emitter)


def provider_name_for_scan(project_origin: str | None) -> str:
    """Demo fixtures are always scanned with the offline provider."""
    if project_origin == "demo_fixture":
        return "mock"
    return (settings.llm_provider or "mock").lower()


def is_offline_provider(provider: LLMProvider | None) -> bool:
    if provider is None:
        return True
    if getattr(provider, "fell_back_to_offline", False) is True:
        return True
    return provider.descriptor.provider in OFFLINE_PROVIDERS
