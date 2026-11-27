"""
DeepSeek provider: a thin preset of the generic OpenAI-compatible provider (Issue 9).

Kept as its own class so existing imports and tests keep working; all behaviour
(redaction, JSON validation, one repair retry, transport retries) lives in
OpenAICompatibleProvider.
"""
from __future__ import annotations

import os

import httpx

from app.llm.providers.openai_compatible_provider import OpenAICompatibleProvider

DEFAULT_DEEPSEEK_MODEL = "deepseek-chat"
# Kept for backwards compatibility; no longer a restriction (any model id is allowed).
SUPPORTED_DEEPSEEK_MODELS = frozenset({"deepseek-chat", "deepseek-reasoner"})


class DeepSeekProvider(OpenAICompatibleProvider):
    def __init__(
        self,
        api_key: str | None = None,
        model_id: str = DEFAULT_DEEPSEEK_MODEL,
        base_url: str = "https://api.deepseek.com",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        resolved_key = (api_key or os.environ.get("DEEPSEEK_API_KEY") or "").strip()
        if not resolved_key:
            raise ValueError("DEEPSEEK_API_KEY is required for DeepSeekProvider.")
        super().__init__(
            api_key=resolved_key,
            model_id=(model_id or "").strip() or DEFAULT_DEEPSEEK_MODEL,
            base_url=base_url,
            provider_id="deepseek",
            client=client,
        )
