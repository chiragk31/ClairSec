"""
Generic OpenAI-compatible chat provider (LLM.md §1).

Works with any server that exposes `{base_url}/chat/completions` and Bearer auth:
OpenAI, Gemini's compat endpoint, DeepSeek, Groq, OpenRouter, Mistral, Together, xAI,
vLLM/LM Studio and friends. httpx only; no vendor SDK.

Contract is identical to every other provider: typed request, redacted outbound
text (C5.1/C5.2), JSON output validated against the Pydantic schema with exactly ONE
repair retry, bounded transport retries with jittered backoff. Malformed output after
the repair is reported as `malformed_output=True`; it is never replaced by mock data.
Transport failures raise ProviderError (never carrying the API key) so a
FallbackProvider can move on.
"""
from __future__ import annotations

import asyncio
import json
import random
import re
import time
from typing import Any

import httpx
from pydantic import ValidationError

from app.llm import errors as E
from app.llm.models import LLMRequest, LLMResponse, ModelDescriptor, TokenUsage
from app.llm.redaction import redact_secrets

_RETRYABLE_STATUS = (429, 500, 502, 503, 504)
_FENCE = re.compile(r"^\s*```(?:json)?\s*([\s\S]*?)\s*```\s*$", re.IGNORECASE)


def extract_json_text(raw: str) -> str:
    """Tolerate models that wrap valid JSON in a code fence or a sentence."""
    text = (raw or "").strip()
    m = _FENCE.match(text)
    if m:
        return m.group(1)
    if text and text[0] not in "{[":
        lo, hi = text.find("{"), text.rfind("}")
        if 0 <= lo < hi:
            return text[lo : hi + 1]
    return text


def _message_text(choice: dict[str, Any]) -> str:
    content = (choice.get("message") or {}).get("content", "")
    if isinstance(content, list):  # some servers return content parts
        return "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return content or ""


class OpenAICompatibleProvider:
    def __init__(
        self,
        api_key: str | None,
        model_id: str,
        base_url: str,
        provider_id: str = "custom",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not (model_id or "").strip():
            raise ValueError(f"No model selected for provider '{provider_id}'.")
        if not (base_url or "").strip():
            raise ValueError(f"No base URL configured for provider '{provider_id}'.")
        self._api_key = (api_key or "").strip()
        self._model_id = model_id.strip()
        self._base_url = base_url.strip().rstrip("/")
        self._provider_id = provider_id
        self._client = client
        self._descriptor = ModelDescriptor(
            provider=provider_id,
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

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    async def _send(self, payload: dict[str, Any], timeout: httpx.Timeout) -> httpx.Response:
        url = f"{self._base_url}/chat/completions"
        if self._client is not None:
            return await self._client.post(url, headers=self._headers(), json=payload, timeout=timeout)
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await client.post(url, headers=self._headers(), json=payload)

    @staticmethod
    def _adapt_payload(payload: dict[str, Any], body: str) -> bool:
        """Drop/rename a parameter the server says it does not accept. Returns True if changed."""
        low = body.lower()
        if "max_completion_tokens" in low and "max_tokens" in payload:
            payload["max_completion_tokens"] = payload.pop("max_tokens")
            return True
        if "response_format" in low and "response_format" in payload:
            payload.pop("response_format")
            return True
        if "temperature" in low and "temperature" in payload:
            payload.pop("temperature")
            return True
        return False

    async def _post_chat(self, payload: dict[str, Any], timeout_s: int, max_attempts: int) -> dict[str, Any]:
        timeout = httpx.Timeout(connect=10.0, read=float(timeout_s), write=30.0, pool=10.0)
        attempts = max(1, max_attempts)
        adaptations = 0
        attempt = 0
        while True:
            attempt += 1
            try:
                resp = await self._send(payload, timeout)
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                if attempt < attempts:
                    await asyncio.sleep(random.uniform(0.2, min(8.0, float(2 ** (attempt - 1)))))
                    continue
                raise E.ProviderError(E.classify_exception(exc), type(exc).__name__) from None
            except httpx.HTTPError as exc:
                raise E.ProviderError(E.classify_exception(exc), type(exc).__name__) from None

            if resp.status_code in _RETRYABLE_STATUS and attempt < attempts:
                await asyncio.sleep(random.uniform(0.2, min(8.0, float(2 ** (attempt - 1)))))
                continue
            if resp.status_code in (400, 422) and adaptations < 3 and self._adapt_payload(payload, resp.text or ""):
                adaptations += 1
                attempt -= 1  # parameter adaptation does not consume a transport attempt
                continue
            if resp.status_code >= 400:
                raise E.from_http_response(resp, self._api_key)
            try:
                data = resp.json()
            except ValueError:
                raise E.ProviderError(E.WRONG_URL, "response was not JSON") from None
            if not isinstance(data, dict) or "choices" not in data:
                raise E.ProviderError(E.WRONG_URL, "response had no 'choices'")
            return data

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
        finish = "stop"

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
            first = choices[0] if choices and isinstance(choices[0], dict) else {}
            raw = _message_text(first)
            finish = first.get("finish_reason") or "stop"
            tok = data.get("usage") or {}
            usage.input_tokens += int(tok.get("prompt_tokens") or 0)
            usage.output_tokens += int(tok.get("completion_tokens") or 0)
            usage.total_tokens = usage.input_tokens + usage.output_tokens

            try:
                parsed = schema.model_validate(json.loads(extract_json_text(raw)))
                return LLMResponse(
                    parsed=parsed,
                    raw_text=raw,
                    usage=usage,
                    latency_ms=int((time.perf_counter() - start) * 1000),
                    attempts=attempt,
                    finish_reason=finish,
                    descriptor=self._descriptor,
                )
            except (json.JSONDecodeError, ValidationError) as exc:
                last_error = redact_secrets(str(exc)[:500])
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
            finish_reason="schema_failure",
            descriptor=self._descriptor,
            malformed_output=True,
            malformed_error=last_error,
        )
