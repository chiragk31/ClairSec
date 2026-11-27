"""
DeepSeek provider via OpenAI-compatible HTTP API (Issue 9).

Uses httpx directly (no litellm / AGPL dependencies).
Enforces secret redaction before outbound send (C5.1/C5.2), JSON output +
Pydantic schema validation with 1 repair retry, and bounded transport retries.
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import time
from typing import Any

import httpx
from pydantic import ValidationError

from app.llm.models import LLMRequest, LLMResponse, ModelDescriptor, TokenUsage
from app.llm.redaction import redact_secrets

SUPPORTED_DEEPSEEK_MODELS = frozenset({"deepseek-chat", "deepseek-reasoner"})


class DeepSeekProvider:
    def __init__(
        self,
        api_key: str | None = None,
        model_id: str = "deepseek-chat",
        base_url: str = "https://api.deepseek.com",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        resolved_key = (api_key or os.environ.get("DEEPSEEK_API_KEY") or "").strip()
        if not resolved_key:
            raise ValueError("DEEPSEEK_API_KEY is required for DeepSeekProvider.")
        self._api_key = resolved_key
        self._model_id = model_id if model_id in SUPPORTED_DEEPSEEK_MODELS else "deepseek-chat"
        self._base_url = base_url.rstrip("/")
        self._client = client
        self._descriptor = ModelDescriptor(
            provider="deepseek",
            model_id=self._model_id,
            max_output_tokens=8192,
            effort=None,
            thinking=None,
            temperature=0.0,
            seed=7,
        )

    @property
    def descriptor(self) -> ModelDescriptor:
        return self._descriptor

    async def _post_chat(self, payload: dict[str, Any], timeout_s: int, max_attempts: int) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        timeout = httpx.Timeout(connect=10.0, read=float(timeout_s), write=30.0, pool=10.0)
        attempts = max(1, max_attempts)
        for attempt in range(1, attempts + 1):
            try:
                if self._client is not None:
                    resp = await self._client.post(
                        f"{self._base_url}/chat/completions",
                        headers=headers,
                        json=payload,
                        timeout=timeout,
                    )
                else:
                    async with httpx.AsyncClient(timeout=timeout) as client:
                        resp = await client.post(
                            f"{self._base_url}/chat/completions",
                            headers=headers,
                            json=payload,
                        )
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < attempts:
                    await asyncio.sleep(random.uniform(0.2, min(8.0, float(2 ** (attempt - 1)))))
                    continue
                resp.raise_for_status()
                return resp.json()
            except (httpx.ConnectError, httpx.TimeoutException) as exc:
                if attempt < attempts:
                    await asyncio.sleep(random.uniform(0.2, min(8.0, float(2 ** (attempt - 1)))))
                    continue
                raise exc
        raise RuntimeError("DeepSeek chat request exhausted retries.")

    async def complete(self, *, request: LLMRequest) -> LLMResponse:
        start = time.perf_counter()
        schema = request.response_schema
        schema_json = json.dumps(schema.model_json_schema())
        system_msg = redact_secrets(
            f"{request.system}\n\nRespond ONLY with valid JSON matching this schema:\n{schema_json}"
        )
        messages: list[dict[str, str]] = [{"role": "system", "content": system_msg}] + [
            {"role": m.role, "content": redact_secrets(m.content)} for m in request.messages
        ]

        usage = TokenUsage()
        last_error: str | None = None
        raw = ""

        for attempt in (1, 2):
            payload: dict[str, Any] = {
                "model": self._model_id,
                "messages": messages,
                "response_format": {"type": "json_object"},
                "max_tokens": min(request.budget.max_output_tokens, 8192),
                "temperature": 0,
            }
            data = await self._post_chat(payload, request.budget.timeout_s, request.budget.max_attempts)
            choices = data.get("choices") or []
            raw = ((choices[0].get("message") or {}).get("content", "") if choices else "") or ""
            tok = data.get("usage") or {}
            usage.input_tokens += int(tok.get("prompt_tokens") or 0)
            usage.output_tokens += int(tok.get("completion_tokens") or 0)
            usage.total_tokens = usage.input_tokens + usage.output_tokens

            try:
                parsed = schema.model_validate(json.loads(raw))
                return LLMResponse(
                    parsed=parsed,
                    raw_text=raw,
                    usage=usage,
                    latency_ms=int((time.perf_counter() - start) * 1000),
                    attempts=attempt,
                    descriptor=self._descriptor,
                )
            except (json.JSONDecodeError, ValidationError) as exc:
                last_error = str(exc)[:500]
                messages = messages + [
                    {"role": "assistant", "content": raw},
                    {
                        "role": "user",
                        "content": (
                            f"Your previous reply did not match the JSON schema: {last_error}. "
                            "Reply again with only valid JSON for the schema."
                        ),
                    },
                ]

        return LLMResponse(
            parsed=None,
            raw_text=raw,
            usage=usage,
            latency_ms=int((time.perf_counter() - start) * 1000),
            attempts=2,
            descriptor=self._descriptor,
            malformed_output=True,
            malformed_error=last_error,
        )
