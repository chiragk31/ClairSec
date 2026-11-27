"""
Ollama provider (FEATURES.md F4 "Live · local AI").

Runs a local model through the Ollama HTTP API with JSON-schema constrained
output. Same contract as every other provider (LLM.md §1, §3): typed request,
mandatory structured output, one repair attempt, never raises on a malformed
answer — returns malformed_output=True instead.
"""
from __future__ import annotations

import asyncio
import json
import random
import time
from typing import Any

import httpx
from pydantic import ValidationError

from app.llm.models import LLMRequest, LLMResponse, ModelDescriptor, TokenUsage


class OllamaProvider:
    def __init__(self, base_url: str, model_id: str, client: httpx.AsyncClient | None = None):
        self._base_url = base_url.rstrip("/")
        self._model_id = model_id
        self._client = client
        self._descriptor = ModelDescriptor(
            provider="ollama",
            model_id=model_id,
            max_output_tokens=8192,
            effort=None,
            thinking=None,
            temperature=0.0,
            seed=7,
        )

    @property
    def descriptor(self) -> ModelDescriptor:
        return self._descriptor

    async def _chat(self, payload: dict[str, Any], timeout_s: int, max_attempts: int = 2) -> dict[str, Any]:
        timeout = httpx.Timeout(connect=10.0, read=float(timeout_s), write=30.0, pool=10.0)
        attempts = max(1, max_attempts)
        for attempt in range(1, attempts + 1):
            try:
                if self._client is not None:
                    resp = await self._client.post(f"{self._base_url}/api/chat", json=payload, timeout=timeout)
                else:
                    async with httpx.AsyncClient(timeout=timeout) as client:
                        resp = await client.post(f"{self._base_url}/api/chat", json=payload)
                if resp.status_code >= 500 and attempt < attempts:
                    await asyncio.sleep(random.uniform(0.2, 2.0))
                    continue
                resp.raise_for_status()
                return resp.json()
            except (httpx.ConnectError, httpx.TimeoutException):
                if attempt < attempts:
                    await asyncio.sleep(random.uniform(0.2, 2.0))
                    continue
                raise
        raise RuntimeError("Ollama chat request exhausted retries.")

    async def complete(self, *, request: LLMRequest) -> LLMResponse:
        start = time.perf_counter()
        schema = request.response_schema
        messages = [{"role": "system", "content": request.system}] + [
            {"role": m.role, "content": m.content} for m in request.messages
        ]
        usage = TokenUsage()
        last_error: str | None = None
        raw = ""
        for attempt in (1, 2):
            payload = {
                "model": self._model_id,
                "messages": messages,
                "stream": False,
                "format": schema.model_json_schema(),
                "options": {
                    "temperature": 0,
                    "seed": 7,
                    "num_ctx": min(32768, request.budget.max_input_tokens),
                    "num_predict": request.budget.max_output_tokens,
                },
            }
            data = await self._chat(payload, request.budget.timeout_s, request.budget.max_attempts)
            raw = (data.get("message") or {}).get("content", "") or ""
            usage.input_tokens += int(data.get("prompt_eval_count") or 0)
            usage.output_tokens += int(data.get("eval_count") or 0)
            usage.total_tokens = usage.input_tokens + usage.output_tokens
            try:
                parsed = schema.model_validate(json.loads(raw))
                return LLMResponse(
                    parsed=parsed, raw_text=raw, usage=usage,
                    latency_ms=int((time.perf_counter() - start) * 1000),
                    attempts=attempt, descriptor=self._descriptor,
                )
            except (json.JSONDecodeError, ValidationError) as exc:
                last_error = str(exc)[:500]
                messages = messages + [
                    {"role": "assistant", "content": raw},
                    {"role": "user", "content": "Your previous reply did not match the JSON schema: "
                     f"{last_error}. Reply again with only valid JSON for the schema."},
                ]
        return LLMResponse(
            parsed=None, raw_text=raw, usage=usage,
            latency_ms=int((time.perf_counter() - start) * 1000), attempts=2,
            descriptor=self._descriptor, malformed_output=True, malformed_error=last_error,
        )
