"""
Settings diagnostics: list models, test a connection, probe reachability.

Everything here sends only fixed, harmless requests (a model list GET, or a tiny
"reply with JSON" completion). No project data. Errors are classified into plain-language
classes and are scrubbed of the API key before they leave this module.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
from pydantic import BaseModel

from app.llm import errors as E
from app.llm.catalog import KIND_ANTHROPIC, KIND_MOCK, KIND_OLLAMA, KIND_OPENAI_COMPAT, get_spec
from app.llm.models import AgentName, CallBudget, LLMRequest, Message, TrustLevel
from app.llm.user_config import ResolvedProvider

MODELS_TIMEOUT_S = 8.0
TEST_TIMEOUT_S = 25.0
PROBE_TTL_S = 30.0
MAX_MODELS = 500
ANTHROPIC_MODELS_URL = "https://api.anthropic.com/v1/models"
ANTHROPIC_VERSION = "2023-06-01"


class _Ping(BaseModel):
    ok: bool


def _headers(r: ResolvedProvider) -> dict[str, str]:
    if r.kind == KIND_ANTHROPIC:
        return {"x-api-key": r.api_key, "anthropic-version": ANTHROPIC_VERSION}
    return {"Authorization": f"Bearer {r.api_key}"} if r.api_key else {}


def parse_model_ids(kind: str, payload: Any, provider_id: str = "") -> list[str]:
    """Extract model ids from the response shapes OpenAI-style servers, Ollama and Anthropic use."""
    items: list[Any] = []
    if isinstance(payload, dict):
        for key in ("data", "models"):
            if isinstance(payload.get(key), list):
                items = payload[key]
                break
    elif isinstance(payload, list):
        items = payload
    ids: list[str] = []
    for it in items:
        mid = None
        if isinstance(it, str):
            mid = it
        elif isinstance(it, dict):
            mid = it.get("id") or it.get("name") or it.get("model")
        if not isinstance(mid, str) or not mid.strip():
            continue
        mid = mid.strip()
        if provider_id == "gemini" and mid.startswith("models/"):
            mid = mid[len("models/"):]
        if mid not in ids:
            ids.append(mid)
    return sorted(ids)[:MAX_MODELS]


async def _get(url: str, headers: dict[str, str], client: httpx.AsyncClient | None) -> httpx.Response:
    timeout = httpx.Timeout(MODELS_TIMEOUT_S, connect=5.0)
    if client is not None:
        return await client.get(url, headers=headers, timeout=timeout)
    async with httpx.AsyncClient(timeout=timeout) as c:
        return await c.get(url, headers=headers)


async def list_models(r: ResolvedProvider, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """
    Return {"models": [...], "source": "live" | "static"}. Raises ProviderError (key-free).
    Anthropic falls back to the catalog's static list when its API cannot be reached.
    """
    spec = get_spec(r.id)
    suggested = list(spec.suggested_models) if spec else []
    if r.kind == KIND_MOCK:
        return {"models": [], "source": "static"}

    if r.kind == KIND_OLLAMA:
        url = f"{r.base_url}/api/tags"
    elif r.kind == KIND_ANTHROPIC:
        if not r.api_key:
            return {"models": suggested, "source": "static"}
        url = ANTHROPIC_MODELS_URL
    else:
        if not r.base_url:
            raise E.ProviderError(E.WRONG_URL, "no base URL")
        url = f"{r.base_url}/models"

    try:
        resp = await _get(url, _headers(r), client)
    except httpx.HTTPError as exc:
        if r.kind == KIND_ANTHROPIC:
            return {"models": suggested, "source": "static"}
        raise E.ProviderError(E.classify_exception(exc), type(exc).__name__) from None
    if resp.status_code >= 400:
        if r.kind == KIND_ANTHROPIC and resp.status_code not in (401, 403):
            return {"models": suggested, "source": "static"}
        raise E.from_http_response(resp, r.api_key)
    try:
        payload = resp.json()
    except ValueError:
        raise E.ProviderError(E.WRONG_URL, "response was not JSON") from None
    ids = parse_model_ids(r.kind, payload, r.id)
    if not ids and r.kind == KIND_OPENAI_COMPAT and not isinstance(payload, (dict, list)):
        raise E.ProviderError(E.WRONG_URL, "unexpected response shape")
    return {"models": ids, "source": "live"}


async def test_connection(r: ResolvedProvider, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """Send one tiny harmless completion. Never raises; returns the plain-language verdict."""
    from app.llm.factory import provider_from_resolved

    base = {"provider": r.id, "model": r.model, "ok": False, "latency_ms": 0, "error_class": None, "message": ""}
    if r.kind == KIND_MOCK:
        return {**base, "ok": True, "message": "Offline demo needs no connection."}
    if r.key_required and not r.key_set:
        return {**base, "error_class": E.BAD_KEY, "message": "No API key is set for this provider."}
    if not r.model:
        return {**base, "error_class": E.MODEL_NOT_FOUND, "message": "Choose or type a model id first."}
    start = time.perf_counter()
    try:
        provider = provider_from_resolved(r, client=client)
        request = LLMRequest(
            prompt_id="settings.connection_test",
            prompt_version="v1",
            system="You are a connectivity check. Reply only with JSON.",
            messages=[Message(role="user", content='Reply with exactly {"ok": true}')],
            response_schema=_Ping,
            trust=TrustLevel.PRIVILEGED,
            scan_id="settings-test",
            agent=AgentName.ASSISTANT,
            budget=CallBudget(max_attempts=1, timeout_s=20, max_output_tokens=64),
        )
        resp = await asyncio.wait_for(provider.complete(request=request), timeout=TEST_TIMEOUT_S)
    except asyncio.TimeoutError:
        return {**base, "error_class": E.TIMEOUT, "message": E.human_message(E.TIMEOUT)}
    except Exception as exc:  # noqa: BLE001
        cls = E.classify_exception(exc)
        if cls == E.OTHER and not isinstance(exc, (E.ProviderError, httpx.HTTPError)):
            cls = E.classify_message(str(exc))
        return {
            **base,
            "latency_ms": int((time.perf_counter() - start) * 1000),
            "error_class": cls,
            "message": E.scrub(str(exc) if isinstance(exc, E.ProviderError) else E.human_message(cls), r.api_key),
        }
    latency = int((time.perf_counter() - start) * 1000)
    if resp.parsed is not None and not resp.malformed_output:
        return {**base, "ok": True, "latency_ms": latency, "message": "Connected."}
    if resp.finish_reason == "error" and resp.malformed_error:
        cls = E.classify_message(resp.malformed_error)
        return {**base, "latency_ms": latency, "error_class": cls, "message": E.human_message(cls)}
    return {
        **base,
        "latency_ms": latency,
        "error_class": E.OTHER,
        "message": "The model answered but did not return valid JSON; scans need a model that can.",
    }


_probe_cache: dict[tuple, tuple[float, dict[str, Any]]] = {}


def clear_probe_cache() -> None:
    _probe_cache.clear()


async def probe_reachability(r: ResolvedProvider, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """Cached (30 s) short model-list probe: {"reachable": bool, "error_class": str | None}."""
    cache_key = (r.id, r.base_url, r.key_source, bool(r.api_key))
    now = time.monotonic()
    hit = _probe_cache.get(cache_key)
    if hit and now - hit[0] < PROBE_TTL_S:
        return hit[1]
    try:
        await asyncio.wait_for(list_models(r, client), timeout=4.0)
        result: dict[str, Any] = {"reachable": True, "error_class": None}
    except asyncio.TimeoutError:
        result = {"reachable": False, "error_class": E.TIMEOUT}
    except Exception as exc:  # noqa: BLE001
        result = {"reachable": False, "error_class": E.classify_exception(exc)}
    _probe_cache[cache_key] = (now, result)
    return result
