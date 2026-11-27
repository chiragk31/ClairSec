"""
Tests for Issue 10: Resource budget limits, non-attack exclusion, configurable settings,
and partial terminal state when a budget limit is reached.
"""
from __future__ import annotations

import httpx
import pytest

from app.core.config import settings
from app.llm.models import CallBudget
from app.security.http_client import RequestCeilingExceededError, ScopeLockedHttpClient


@pytest.mark.asyncio
async def test_non_attack_requests_do_not_consume_attack_budget():
    """Health/baseline/replay requests (is_attack=False) must not count against attack ceiling."""
    client = ScopeLockedHttpClient(base_url="http://127.0.0.1:8000", max_requests=2, rate_limit_rps=100.0)
    async with client:
        await client._client.aclose()
        client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True}))
        )
        # 5 non-attack requests should succeed even with max_requests=2
        for _ in range(5):
            r = await client.get("/health", is_attack=False)
            assert r.status_code == 200
        assert client.attack_request_count == 0
        assert client.request_count == 5

        # 2 attack requests should succeed, 3rd should raise RequestCeilingExceededError
        await client.get("/api/a", is_attack=True)
        await client.get("/api/b", is_attack=True)
        assert client.attack_request_count == 2
        with pytest.raises(RequestCeilingExceededError):
            await client.get("/api/c", is_attack=True)


def test_configurable_budget_defaults_in_settings_and_call_budget():
    """Settings must expose documented budget defaults used by CallBudget."""
    assert settings.scan_max_attack_requests >= 50
    assert settings.scan_rate_limit_rps > 0
    assert settings.scan_max_duration_s >= 60
    assert settings.llm_max_attempts == 3
    assert settings.llm_timeout_s == 120
    assert settings.llm_max_input_tokens == 100_000
    assert settings.llm_max_output_tokens == 8_000

    b = CallBudget()
    assert b.max_attempts == settings.llm_max_attempts
    assert b.timeout_s == settings.llm_timeout_s
    assert b.max_input_tokens == settings.llm_max_input_tokens
    assert b.max_output_tokens == settings.llm_max_output_tokens
