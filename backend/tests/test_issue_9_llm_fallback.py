"""
Tests for Issue 9: Ollama fixes, DeepSeekProvider (httpx.MockTransport),
FallbackProvider order, secret redaction (canary), schema repair retry,
and mode badge downgrade when falling back to mock.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import httpx
import pytest
from pydantic import BaseModel

from app.llm.models import AgentName, CallBudget, LLMRequest, Message, TrustLevel
from app.llm.providers.deepseek_provider import DeepSeekProvider
from app.llm.providers.fallback_provider import FallbackProvider
from app.llm.providers.mock_provider import MockLLMProvider


class _SampleOut(BaseModel):
    summary: str
    count: int


def _req(content: str = "Analyze this") -> LLMRequest:
    return LLMRequest(
        prompt_id="test.sample",
        prompt_version="v1",
        system="Return JSON",
        messages=[Message(role="user", content=content)],
        response_schema=_SampleOut,
        trust=TrustLevel.QUARANTINED,
        scan_id="scan-llm-1",
        agent=AgentName.BUILDER,
        budget=CallBudget(max_attempts=2, timeout_s=5),
    )


@pytest.mark.asyncio
async def test_deepseek_provider_schema_repair_and_no_canary_leak():
    """DeepSeekProvider repairs malformed JSON once and scrubs canary secrets before send."""
    seen_bodies: list[str] = []
    seen_auth: list[str] = []
    call_idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        seen_auth.append(request.headers.get("authorization", ""))
        seen_bodies.append(request.content.decode("utf-8"))
        if call_idx == 1:
            return httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 2}})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps({"summary": "ok", "count": 2})}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 4},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = DeepSeekProvider(api_key="sk-canary-deepseek-secret-key-9999", model_id="deepseek-chat", client=client)
    resp = await provider.complete(request=_req("Check CANARY_SECRET_XYZ_123 in code"))

    assert resp.malformed_output is False
    assert isinstance(resp.parsed, _SampleOut)
    assert resp.parsed.summary == "ok"
    assert resp.attempts == 2
    assert resp.descriptor.provider == "deepseek"
    # Canary secret must never appear in outbound payload
    assert all("CANARY_SECRET_XYZ_123" not in b for b in seen_bodies)
    assert all("<redacted:canary_secret>" in b for b in seen_bodies)


@pytest.mark.asyncio
async def test_fallback_provider_order_and_mock_downgrade():
    """FallbackProvider tries ollama -> deepseek -> mock on error and records fallback events."""
    events: list[tuple[str, str]] = []

    async def emit(scan_id, agent, kind, title, detail="", **kwargs):
        events.append((kind, title))

    ollama_fail = MagicMock()
    ollama_fail.descriptor = MagicMock(provider="ollama", model_id="llama3.2")
    ollama_fail.complete = MagicMock(side_effect=httpx.ConnectError("Connection refused"))

    def ds_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "upstream unavailable"})

    ds_client = httpx.AsyncClient(transport=httpx.MockTransport(ds_handler))
    ds_fail = DeepSeekProvider(api_key="sk-test-12345678901234567890", client=ds_client)

    mock_ok = MockLLMProvider()

    fb = FallbackProvider(providers=[ollama_fail, ds_fail, mock_ok], emitter=emit)
    resp = await fb.complete(request=_req())

    assert resp.descriptor.provider == "mock"
    assert fb.last_used_provider == "mock"
    assert fb.fell_back_to_offline is True
    assert any("ollama failed" in title.lower() for _, title in events)
