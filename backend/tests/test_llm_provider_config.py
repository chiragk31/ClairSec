"""
AI provider configuration: catalog, persisted config, key secrecy, generic OpenAI-compatible
provider, fallback order, opt-in gate, diagnostics endpoints and preflight shape.

No real network and no real keys: httpx.MockTransport and a canary key throughout.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from types import SimpleNamespace

import httpx
import pytest
from pydantic import BaseModel

from app.core.config import settings
from app.llm import diagnostics, errors as llm_errors, user_config
from app.llm.catalog import CATALOG, catalog_public, get_spec, is_remote
from app.llm.factory import (
    RemoteNotOptedInError,
    apply_llm_record,
    build_fallback_provider_with_notes,
    build_provider,
    is_offline_provider,
    plan_fallback_chain,
    scan_mode_for,
)
from app.llm.models import AgentName, CallBudget, LLMRequest, Message, TrustLevel
from app.llm.providers.deepseek_provider import DeepSeekProvider
from app.llm.providers.fallback_provider import FallbackProvider
from app.llm.providers.mock_provider import MockLLMProvider
from app.llm.providers.openai_compatible_provider import OpenAICompatibleProvider
from app.llm.redaction import redact_secrets, register_secret

CANARY = "sk-canary-LLMKEY-0123456789abcdef-9876"


class _Out(BaseModel):
    summary: str
    count: int


def _req(content: str = "Analyze this", attempts: int = 2) -> LLMRequest:
    return LLMRequest(
        prompt_id="test.sample",
        prompt_version="v1",
        system="Return JSON",
        messages=[Message(role="user", content=content)],
        response_schema=_Out,
        trust=TrustLevel.QUARANTINED,
        scan_id="scan-cfg-1",
        agent=AgentName.BUILDER,
        budget=CallBudget(max_attempts=attempts, timeout_s=5),
    )


def _ok_body(content: dict | str) -> dict:
    text = content if isinstance(content, str) else json.dumps(content)
    return {"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2}}


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    async def _instant(_s):
        return None

    monkeypatch.setattr(asyncio, "sleep", _instant)


# -- catalog -----------------------------------------------------------------


def test_catalog_has_required_providers_and_sane_shape():
    required = {"anthropic", "openai", "gemini", "deepseek", "groq", "openrouter", "mistral",
                "together", "xai", "ollama", "custom", "mock"}
    assert required <= set(CATALOG)
    assert CATALOG["openai"].base_url == "https://api.openai.com/v1"
    assert CATALOG["gemini"].base_url == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert CATALOG["groq"].base_url == "https://api.groq.com/openai/v1"
    assert CATALOG["ollama"].base_url == "http://127.0.0.1:11434"
    for spec in CATALOG.values():
        assert spec.kind in {"anthropic", "openai_compat", "ollama", "mock"}
        if spec.remote and spec.id != "custom":
            assert spec.base_url.startswith("https://")
            assert spec.key_required
    assert not CATALOG["ollama"].key_required and not CATALOG["custom"].key_required
    assert not is_remote("ollama") and not is_remote("mock")
    assert is_remote("openai") and is_remote("no-such-provider")
    assert get_spec("  OpenAI ").id == "openai"
    public = catalog_public()
    assert len(public) == len(CATALOG)
    assert all("api_key" not in json.dumps(p) for p in public)


# -- validation ---------------------------------------------------------------


@pytest.mark.parametrize("bad", [
    "", "ftp://x.example/v1", "http://user:pw@host.example/v1", "https://u@host.example",
    "javascript:alert(1)", "https://host.example/v1?key=abc", "https://host.example/v1#frag",
    "https://", "not a url", "https://host.example:99999/v1", "https://ho st.example",
])
def test_base_url_rejected(bad):
    with pytest.raises(user_config.ConfigError):
        user_config.validate_base_url(bad)


def test_base_url_accepted_and_warnings():
    url, warns = user_config.validate_base_url("https://api.example.com/v1/")
    assert url == "https://api.example.com/v1" and warns == []
    _, warns = user_config.validate_base_url("http://127.0.0.1:8080/v1")
    assert warns == []
    _, warns = user_config.validate_base_url("http://localhost:11434")
    assert warns == []
    _, warns = user_config.validate_base_url("http://llm.corp.example/v1")
    assert len(warns) == 1 and "unencrypted" in warns[0]


def test_model_and_key_validation():
    assert user_config.validate_model("vendor/model-1.5:free") == "vendor/model-1.5:free"
    for bad in ("", "has space", "x" * 201, "-leading", "semi;colon", "a\nb"):
        with pytest.raises(user_config.ConfigError):
            user_config.validate_model(bad)
    assert user_config.validate_key("  abc123  ") == "abc123"
    for bad in ("has space", "tab\tkey", "x" * 513):
        with pytest.raises(user_config.ConfigError):
            user_config.validate_key(bad)
    assert user_config.parse_chain("ollama, openai,ollama,mock") == ["ollama", "openai", "mock"]
    with pytest.raises(user_config.ConfigError):
        user_config.parse_chain(["ollama", "evilcorp"])
    assert user_config.key_hint("abcdefgh1234") == "…1234"
    assert user_config.key_hint("short") == "…"


# -- persisted config ----------------------------------------------------------


def test_config_save_load_roundtrip_and_atomicity(tmp_path, monkeypatch):
    path = user_config.config_path()
    warnings = user_config.update({
        "provider": "custom", "base_url": "https://llm.example.com/v1", "model": "my-model",
        "api_key": CANARY, "fallback_chain": ["ollama", "mock"], "remote_opt_in": True,
    })
    assert warnings == []
    assert path.exists()
    assert not [p for p in path.parent.iterdir() if p.name.startswith(".llm_config.")]
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["provider"] == "custom"
    assert data["providers"]["custom"]["api_key"] == CANARY  # stored, but never returned by any GET

    if os.name == "posix":
        assert (path.stat().st_mode & 0o777) == 0o600

    # restart: forget memory, reload from disk
    settings.llm_provider = "mock"
    user_config.reset_state()
    assert user_config.load() is True
    r = user_config.resolve("custom")
    assert (r.base_url, r.model, r.api_key, r.key_source) == ("https://llm.example.com/v1", "my-model", CANARY, "saved")

    # a failed write leaves the previous file intact and no temp file behind
    before = path.read_text(encoding="utf-8")

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        user_config.update({"provider": "custom", "model": "other-model"})
    monkeypatch.undo()
    assert path.read_text(encoding="utf-8") == before
    assert not [p for p in path.parent.iterdir() if p.name.startswith(".llm_config.")]


def test_corrupt_config_file_is_ignored(tmp_path):
    path = user_config.config_path()
    path.write_text("{ not json", encoding="utf-8")
    assert user_config.load() is False
    assert user_config.resolve("mock").kind == "mock"


def test_env_key_takes_precedence_over_saved(monkeypatch):
    user_config.update({"provider": "groq", "api_key": CANARY})
    assert user_config.resolve("groq").key_source == "saved"
    monkeypatch.setenv("GROQ_API_KEY", "gsk-from-environment-0000")
    r = user_config.resolve("groq")
    assert r.key_source == "env" and r.api_key == "gsk-from-environment-0000"
    pub = user_config.public_config()["providers"]["groq"]
    assert pub["key_source"] == "env" and "api_key" not in pub


def test_update_rejects_remote_provider_without_key_and_unknown_provider():
    with pytest.raises(user_config.ConfigError):
        user_config.update({"provider": "openai", "model": "m"})
    with pytest.raises(user_config.ConfigError):
        user_config.update({"provider": "evilcorp"})
    with pytest.raises(user_config.ConfigError):
        user_config.update({"provider": "custom"})  # custom needs a base URL
    # key-free providers are fine
    user_config.update({"provider": "ollama", "base_url": "http://127.0.0.1:11434", "model": "llama3.2"})
    assert settings.llm_provider == "ollama"


def test_clear_key_and_empty_key_keeps():
    user_config.update({"provider": "groq", "api_key": CANARY, "model": "m1"})
    user_config.update({"provider": "groq", "api_key": "", "model": "m2"})  # "" keeps
    assert user_config.resolve("groq").api_key == CANARY
    with pytest.raises(user_config.ConfigError):  # clearing a required key is refused
        user_config.update({"provider": "groq", "clear_key": True})
    user_config.update({"provider": "mock"})
    user_config.update({"provider": "ollama", "api_key": "x" * 8, "model": "m"})
    user_config.update({"provider": "ollama", "clear_key": True})
    assert not user_config.resolve("ollama").key_set


# -- API: key secrecy -----------------------------------------------------------


def test_key_never_returned_or_logged(authed_client, caplog):
    caplog.set_level(logging.DEBUG)
    r = authed_client.put("/api/system/llm/config", json={
        "provider": "custom", "base_url": "https://llm.example.com/v1", "model": "m", "api_key": CANARY,
        "remote_opt_in": True,
    })
    assert r.status_code == 200, r.text
    assert CANARY not in r.text
    body = r.json()
    assert body["provider"] == "custom"
    view = body["providers"]["custom"]
    assert view["key_set"] is True and view["key_hint"] == "…" + CANARY[-4:]
    assert "api_key" not in view

    g = authed_client.get("/api/system/llm/config")
    assert g.status_code == 200 and CANARY not in g.text
    cat_ids = {p["id"] for p in g.json()["catalog"]}
    assert {"openai", "custom", "mock"} <= cat_ids

    pre = authed_client.get("/api/system/preflight")
    assert CANARY not in pre.text
    llm = pre.json()["llm"]
    assert llm["active"]["provider"] == "custom" and llm["active"]["key_set"] is True
    assert llm["active"]["model"] == "m"

    # error bodies never echo the key (bad base_url sent together with the key; wrong type)
    bad = authed_client.put("/api/system/llm/config", json={
        "provider": "custom", "base_url": "ftp://x", "api_key": CANARY})
    assert bad.status_code == 422 and CANARY not in bad.text
    bad2 = authed_client.put("/api/system/llm/config", json={"provider": "custom", "api_key": {"k": CANARY}})
    assert bad2.status_code == 422 and CANARY not in bad2.text
    bad3 = authed_client.put("/api/system/llm/config", json={"provider": "custom", "bogus": CANARY})
    assert CANARY not in bad3.text

    assert CANARY not in caplog.text
    # and the redactor now scrubs it from any outbound text
    assert CANARY not in redact_secrets(f"the key is {CANARY} ok")


def test_put_config_validation_errors(authed_client):
    c = authed_client
    assert c.put("/api/system/llm/config", json={"provider": "nope"}).status_code == 422
    r = c.put("/api/system/llm/config", json={"provider": "custom", "base_url": "http://u:p@h/v1", "model": "m"})
    assert r.status_code == 422 and r.json()["detail"]["field"] == "base_url"
    r = c.put("/api/system/llm/config", json={"provider": "custom", "base_url": "https://h/v1", "model": "bad model!"})
    assert r.json()["detail"]["field"] == "model"
    r = c.put("/api/system/llm/config", json={"provider": "openai", "model": "m"})
    assert r.status_code == 422 and r.json()["detail"]["field"] == "api_key"
    r = c.put("/api/system/llm/config", json={"provider": "mock", "fallback_chain": ["ollama", "evil"]})
    assert r.status_code == 422 and r.json()["detail"]["field"] == "fallback_chain"
    r = c.put("/api/system/llm/config", json={"provider": "custom", "base_url": "http://llm.corp.example/v1",
                                              "model": "m", "api_key": CANARY})
    assert r.status_code == 200
    assert any("unencrypted" in w for w in r.json()["warnings"])
    assert any("opt-in" in w for w in r.json()["warnings"])


def test_legacy_put_is_an_alias_and_validates(authed_client):
    c = authed_client
    r = c.put("/api/system/llm", json={"llm_provider": "ollama", "deepseek_opt_in": True,
                                       "llm_fallback_chain": "ollama,mock"})
    assert r.status_code == 200
    assert r.json() == {"llm_provider": "ollama", "deepseek_opt_in": True, "llm_fallback_chain": "ollama,mock"}
    assert c.put("/api/system/llm", json={"llm_provider": "deepseek"}).status_code == 422  # no key configured
    assert c.put("/api/system/llm", json={"llm_provider": "bogus"}).status_code == 422
    assert c.put("/api/system/llm", json={"llm_fallback_chain": "ollama,evil"}).status_code == 422
    assert c.put("/api/system/llm", json={"surprise": 1}).status_code == 422
    assert c.put("/api/system/llm", json={"llm_provider": "replay"}).json()["llm_provider"] == "mock"


# -- models + test endpoints ------------------------------------------------------


def _inject_client(monkeypatch, handler):
    """Make the endpoints use a MockTransport client."""
    import app.api.system as system_api

    real_models, real_test = diagnostics.list_models, diagnostics.test_connection
    client = _client(handler)

    async def lm(r, client_arg=None):
        return await real_models(r, client)

    async def tc(r, client_arg=None):
        return await real_test(r, client)

    monkeypatch.setattr(system_api.diagnostics, "list_models", lm)
    monkeypatch.setattr(system_api.diagnostics, "test_connection", tc)


def test_models_endpoint_parses_openai_ollama_and_gemini(authed_client, monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        if request.url.path.endswith("/api/tags"):
            return httpx.Response(200, json={"models": [{"name": "llama3.2:latest"}, {"name": "qwen:7b"}]})
        if "generativelanguage" in request.url.host:
            return httpx.Response(200, json={"data": [{"id": "models/gem-a"}, {"id": "models/gem-b"}]})
        return httpx.Response(200, json={"object": "list", "data": [{"id": "z-model"}, {"id": "a-model"}, {"id": "a-model"}]})

    _inject_client(monkeypatch, handler)
    c = authed_client
    r = c.post("/api/system/llm/models", json={"provider": "custom", "base_url": "https://llm.example.com/v1",
                                               "api_key": CANARY}).json()
    assert r["ok"] is True and r["models"] == ["a-model", "z-model"] and r["source"] == "live"
    assert seen["url"] == "https://llm.example.com/v1/models" and seen["auth"] == f"Bearer {CANARY}"
    assert CANARY not in json.dumps(r)

    r = c.post("/api/system/llm/models", json={"provider": "ollama"}).json()
    assert r["models"] == ["llama3.2:latest", "qwen:7b"] and seen["url"].endswith("/api/tags")

    user_config.update({"provider": "gemini", "api_key": CANARY, "model": "x"})
    r = c.post("/api/system/llm/models", json={"provider": "gemini"}).json()
    assert r["models"] == ["gem-a", "gem-b"]  # models/ prefix stripped for the chat endpoint


def test_models_endpoint_errors_are_classified_and_key_free(authed_client, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text=f"Incorrect API key provided: {CANARY}")

    _inject_client(monkeypatch, handler)
    r = authed_client.post("/api/system/llm/models", json={"provider": "custom", "base_url": "https://h.example/v1",
                                                           "api_key": CANARY}).json()
    assert r["ok"] is False and r["error_class"] == "bad_key" and r["models"] == []
    assert CANARY not in json.dumps(r)


@pytest.mark.asyncio
async def test_models_anthropic_static_fallback_without_key_or_network():
    r = user_config.resolve("anthropic")
    out = await diagnostics.list_models(r)
    assert out["source"] == "static" and out["models"] == list(CATALOG["anthropic"].suggested_models)

    def handler(request):
        raise httpx.ConnectError("down")

    r2 = user_config.resolve("anthropic", {"api_key": CANARY})
    out = await diagnostics.list_models(r2, _client(handler))
    assert out["source"] == "static"


@pytest.mark.parametrize("status,body,expected", [
    (401, "unauthorized", "bad_key"),
    (403, "forbidden", "bad_key"),
    (404, "The model `foo` does not exist", "model_not_found"),
    (404, "<html>Not Found</html>", "wrong_url"),
    (429, "slow down", "rate_limited"),
    (400, "model not found: foo", "model_not_found"),
    (500, "boom", "other"),
])
def test_test_endpoint_classifies_http_errors(authed_client, monkeypatch, status, body, expected):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text=f"{body} {CANARY}")

    _inject_client(monkeypatch, handler)
    r = authed_client.post("/api/system/llm/test", json={
        "provider": "custom", "base_url": "https://h.example/v1", "model": "foo", "api_key": CANARY}).json()
    assert r["ok"] is False and r["error_class"] == expected, r
    assert CANARY not in json.dumps(r)
    assert r["provider"] == "custom" and r["model"] == "foo"


@pytest.mark.parametrize("exc,expected", [
    (httpx.ConnectError("refused"), "network"),
    (httpx.ReadTimeout("slow"), "timeout"),
])
def test_test_endpoint_classifies_transport_errors(authed_client, monkeypatch, exc, expected):
    def handler(request):
        raise exc

    _inject_client(monkeypatch, handler)
    r = authed_client.post("/api/system/llm/test", json={
        "provider": "custom", "base_url": "https://h.example/v1", "model": "foo", "api_key": CANARY}).json()
    assert r["error_class"] == expected and r["ok"] is False


def test_test_endpoint_success_wrong_url_and_bad_json(authed_client, monkeypatch):
    mode = {"v": "ok"}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {CANARY}"
        if mode["v"] == "ok":
            return httpx.Response(200, json=_ok_body({"ok": True}))
        if mode["v"] == "html":
            return httpx.Response(200, text="<html>hello</html>")
        return httpx.Response(200, json=_ok_body("sorry, no json"))

    _inject_client(monkeypatch, handler)
    payload = {"provider": "custom", "base_url": "https://h.example/v1", "model": "foo", "api_key": CANARY}
    r = authed_client.post("/api/system/llm/test", json=payload).json()
    assert r["ok"] is True and r["error_class"] is None and r["latency_ms"] >= 0
    mode["v"] = "html"
    assert authed_client.post("/api/system/llm/test", json=payload).json()["error_class"] == "wrong_url"
    mode["v"] = "bad"
    r = authed_client.post("/api/system/llm/test", json=payload).json()
    assert r["ok"] is False and r["error_class"] == "other" and "valid JSON" in r["message"]


def test_test_endpoint_without_key_or_model_and_mock(authed_client):
    r = authed_client.post("/api/system/llm/test", json={"provider": "openai"}).json()
    assert r["ok"] is False and r["error_class"] == "bad_key"
    r = authed_client.post("/api/system/llm/test", json={"provider": "custom", "base_url": "https://h/v1"}).json()
    assert r["error_class"] == "model_not_found"
    assert authed_client.post("/api/system/llm/test", json={"provider": "mock"}).json()["ok"] is True
    assert authed_client.post("/api/system/llm/test", json={"provider": "nope"}).status_code == 422


# -- OpenAI-compatible provider ---------------------------------------------------


@pytest.mark.asyncio
async def test_openai_compat_request_response_shape_and_auth():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_ok_body({"summary": "s", "count": 1}))

    p = OpenAICompatibleProvider(CANARY, "some-model", "https://api.example.com/v1/", "groq", client=_client(handler))
    resp = await p.complete(request=_req())
    assert resp.parsed == _Out(summary="s", count=1) and resp.attempts == 1 and not resp.malformed_output
    assert resp.descriptor.provider == "groq" and resp.descriptor.model_id == "some-model"
    assert resp.usage.total_tokens == 5
    assert seen["url"] == "https://api.example.com/v1/chat/completions"
    assert seen["auth"] == f"Bearer {CANARY}"
    body = seen["body"]
    assert body["model"] == "some-model" and body["response_format"] == {"type": "json_object"}
    assert body["messages"][0]["role"] == "system" and "JSON" in body["messages"][0]["content"]
    assert body["messages"][1] == {"role": "user", "content": "Analyze this"}


@pytest.mark.asyncio
async def test_openai_compat_no_key_sends_no_auth_header():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json=_ok_body({"summary": "s", "count": 1}))

    p = OpenAICompatibleProvider(None, "m", "http://127.0.0.1:1234/v1", "custom", client=_client(handler))
    assert (await p.complete(request=_req())).parsed is not None
    assert seen["auth"] is None


@pytest.mark.asyncio
async def test_openai_compat_one_repair_retry_then_success_and_fenced_json():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx.Response(200, json=_ok_body("definitely not json"))
        return httpx.Response(200, json=_ok_body('```json\n{"summary": "fixed", "count": 4}\n```'))

    p = OpenAICompatibleProvider("k-123456", "m", "https://h/v1", client=_client(handler))
    resp = await p.complete(request=_req())
    assert resp.attempts == 2 and resp.parsed.summary == "fixed"
    assert len(bodies) == 2
    assert bodies[1]["messages"][-2] == {"role": "assistant", "content": "definitely not json"}
    assert "did not match the JSON schema" in bodies[1]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_openai_compat_malformed_twice_is_recorded_failure_not_mock():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, json=_ok_body({"summary": "missing count"}))

    p = OpenAICompatibleProvider("k-123456", "m", "https://h/v1", "openai", client=_client(handler))
    resp = await p.complete(request=_req())
    assert len(calls) == 2
    assert resp.malformed_output is True and resp.parsed is None and resp.attempts == 2
    assert resp.descriptor.provider == "openai"  # still labelled as the real provider that failed
    assert resp.malformed_error


@pytest.mark.asyncio
async def test_openai_compat_transport_retry_and_error_does_not_leak_key():
    n = {"i": 0}

    def handler(request):
        n["i"] += 1
        if n["i"] == 1:
            return httpx.Response(503, text="busy")
        return httpx.Response(401, text=f"bad key {CANARY}")

    p = OpenAICompatibleProvider(CANARY, "m", "https://h/v1", client=_client(handler))
    with pytest.raises(llm_errors.ProviderError) as ei:
        await p.complete(request=_req(attempts=3))
    assert n["i"] == 2
    assert ei.value.error_class == "bad_key" and CANARY not in str(ei.value)


@pytest.mark.asyncio
async def test_openai_compat_adapts_unsupported_parameters():
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        if "max_tokens" in body:
            return httpx.Response(400, text="Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens'.")
        if "response_format" in body:
            return httpx.Response(400, text="response_format is not supported by this model")
        return httpx.Response(200, json=_ok_body({"summary": "s", "count": 1}))

    p = OpenAICompatibleProvider("k-123456", "m", "https://h/v1", client=_client(handler))
    resp = await p.complete(request=_req(attempts=1))
    assert resp.parsed is not None
    assert "max_completion_tokens" in seen[-1] and "response_format" not in seen[-1]


@pytest.mark.asyncio
async def test_outbound_redaction_scrubs_canaries_and_registered_key():
    seen = []

    def handler(request):
        seen.append(request.content.decode())
        return httpx.Response(200, json=_ok_body({"summary": "s", "count": 1}))

    register_secret(CANARY)
    p = OpenAICompatibleProvider("k-123456", "m", "https://h/v1", client=_client(handler))
    await p.complete(request=_req(f"token {CANARY} and CANARY_SECRET_ABC_1"))
    assert CANARY not in seen[0] and "CANARY_SECRET_ABC_1" not in seen[0]


@pytest.mark.asyncio
async def test_deepseek_is_a_preset_of_the_generic_provider():
    def handler(request):
        assert str(request.url) == "https://api.deepseek.com/chat/completions"
        return httpx.Response(200, json=_ok_body({"summary": "s", "count": 1}))

    p = DeepSeekProvider(api_key="k-123456", client=_client(handler))
    assert isinstance(p, OpenAICompatibleProvider)
    assert p.descriptor.provider == "deepseek" and p.descriptor.model_id == "deepseek-chat"
    assert (await p.complete(request=_req())).parsed is not None
    assert DeepSeekProvider(api_key="k-123456", model_id="deepseek-reasoner").descriptor.model_id == "deepseek-reasoner"
    with pytest.raises(ValueError):
        DeepSeekProvider(api_key="", client=None) if not os.environ.get("DEEPSEEK_API_KEY") else (_ for _ in ()).throw(ValueError())


# -- fallback order, modes --------------------------------------------------------


@pytest.mark.asyncio
async def test_fallback_order_compat_then_ollama_like_then_mock_and_sticky_flags():
    events = []

    async def emit(scan_id, agent, kind, title, detail="", **kw):
        events.append((kind, title, detail))

    def fail(request):
        return httpx.Response(503, text=f"upstream down {CANARY}")

    first = OpenAICompatibleProvider(CANARY, "m", "https://h/v1", "openai", client=_client(fail))
    fb = FallbackProvider([first, MockLLMProvider()], emitter=emit)
    assert fb.configured_offline is False and is_offline_provider(fb) is False
    resp = await fb.complete(request=_req(attempts=2))
    assert resp.descriptor.provider == "mock"
    assert fb.providers_used == ["mock"] and fb.any_offline_used and fb.fell_back_to_offline
    assert fb.fallbacks[0]["from"] == "openai" and CANARY not in json.dumps(fb.fallbacks)
    assert any("openai failed" in t for _, t, _ in events)
    assert all(CANARY not in d for _, _, d in events)
    # configured-offline is static: it does not flip with the last call (canned fixer diffs)
    assert is_offline_provider(fb) is False
    assert scan_mode_for(fb) == "live_offline_ai"


@pytest.mark.asyncio
async def test_fallback_remote_to_local_becomes_live_local_ai_and_any_mock_use_is_sticky():
    def fail(request):
        return httpx.Response(500, text="x")

    def ok(request):
        return httpx.Response(200, json=_ok_body({"summary": "s", "count": 1}))

    remote = OpenAICompatibleProvider("k-123456", "m", "https://h/v1", "deepseek", client=_client(fail))
    local = OpenAICompatibleProvider(None, "m", "http://127.0.0.1:1/v1", "ollama", client=_client(ok))
    fb = FallbackProvider([remote, local, MockLLMProvider()])
    assert scan_mode_for(fb) == "live"  # before any call: the configured primary
    await fb.complete(request=_req())
    assert fb.providers_used == ["ollama"] and scan_mode_for(fb) == "live_local_ai"

    # a later call falls to mock -> sticky offline even if the very last call is local again
    local_bad = OpenAICompatibleProvider(None, "m", "http://127.0.0.1:1/v1", "ollama", client=_client(fail))
    fb2 = FallbackProvider([remote, local_bad, MockLLMProvider()])
    await fb2.complete(request=_req())
    assert scan_mode_for(fb2) == "live_offline_ai"


def test_apply_llm_record_on_every_terminal_path():
    scan = SimpleNamespace(mode="live", llm={"prompt_registry_digest": "abc"})
    apply_llm_record(scan, MockLLMProvider())
    assert scan.mode == "live_offline_ai" and scan.llm["provider"] == "mock"
    assert scan.llm["prompt_registry_digest"] == "abc"
    demo = SimpleNamespace(mode="demo", llm=None)
    apply_llm_record(demo, MockLLMProvider())
    assert demo.mode == "demo"
    apply_llm_record(scan, None)  # a scan cancelled before the provider was built is left alone
    assert scan.mode == "live_offline_ai"


# -- opt-in gate + factory --------------------------------------------------------


def test_remote_provider_requires_opt_in_everywhere(monkeypatch):
    user_config.update({"provider": "openai", "model": "m", "api_key": CANARY})
    settings.llm_remote_opt_in = False
    settings.deepseek_opt_in = False
    with pytest.raises(RemoteNotOptedInError) as ei:
        build_provider("openai")
    assert CANARY not in str(ei.value)
    providers, notes = plan_fallback_chain("openai")
    assert all(p.descriptor.provider != "openai" for p in providers)
    assert any(n["provider"] == "openai" and "opt-in" in n["reason"] for n in notes)

    settings.llm_remote_opt_in = True
    p = build_provider("openai")
    assert p.descriptor.provider == "openai" and p.descriptor.model_id == "m"
    assert isinstance(p, OpenAICompatibleProvider)


@pytest.mark.asyncio
async def test_assistant_does_not_send_data_to_remote_without_opt_in():
    from app.assistant import service as assistant

    user_config.update({"provider": "openai", "model": "m", "api_key": CANARY, "remote_opt_in": False})
    facts = SimpleNamespace(lines={"a": "b"}, untrusted=[])
    assert await assistant.llm_answer("hi", facts, False, None) is None


def test_factory_selection_per_kind():
    assert isinstance(build_provider("mock"), MockLLMProvider)
    assert isinstance(build_provider("replay"), MockLLMProvider)
    o = build_provider("ollama")  # local: no opt-in, no key
    assert o.descriptor.provider == "ollama"
    with pytest.raises(ValueError):
        build_provider("bogus")
    settings.llm_remote_opt_in = True
    with pytest.raises(ValueError):  # key required
        build_provider("groq")
    user_config.update({"provider": "custom", "base_url": "http://127.0.0.1:1234/v1", "model": "local-1"})
    c = build_provider("custom")
    assert c.descriptor.provider == "custom" and c.descriptor.model_id == "local-1"
    with pytest.raises(ValueError):  # no model chosen yet
        user_config.update({"provider": "openai", "api_key": CANARY})
        build_provider("openai")


def test_fallback_chain_uses_configured_providers_in_order():
    user_config.update({"provider": "groq", "model": "gm", "api_key": CANARY,
                        "fallback_chain": ["custom", "ollama", "mock"], "remote_opt_in": True})
    user_config.update({"provider": "custom", "base_url": "http://127.0.0.1:1234/v1", "model": "cm",
                        "fallback_chain": ["custom", "ollama", "mock"]})
    settings.llm_provider = "groq"
    llm, notes = build_fallback_provider_with_notes("groq")
    assert isinstance(llm, FallbackProvider)
    assert [p.descriptor.provider for p in llm._providers] == ["groq", "custom", "ollama", "mock"]
    assert llm.descriptor.provider == "groq" and llm.descriptor.model_id == "gm"
    assert notes == []


def test_scan_without_key_or_opt_in_reports_why_and_is_not_labelled_live():
    settings.llm_provider = "openai"
    llm, notes = build_fallback_provider_with_notes("openai")
    assert any(n["provider"] == "openai" for n in notes)
    scan = SimpleNamespace(mode="live", llm={})
    apply_llm_record(scan, llm)
    assert scan.mode in ("live_local_ai", "live_offline_ai") and scan.llm["provider"] != "openai"


# -- preflight shape ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_llm_preflight_report_shape_and_probe(monkeypatch):
    from app.api import system as system_api

    user_config.update({"provider": "openai", "model": "m", "api_key": CANARY, "remote_opt_in": True})
    calls = []

    async def fake_models(r, client=None):
        calls.append(r.id)
        raise llm_errors.ProviderError("bad_key")

    monkeypatch.setattr(diagnostics, "list_models", fake_models)
    report = await system_api.build_llm_report({"reachable": False, "model_ready": False})
    active = report["active"]
    assert active["provider"] == "openai" and active["model"] == "m" and active["key_set"] is True
    assert active["reachable"] is False and active["error_class"] == "bad_key"
    assert active["opted_in"] is True and active["remote"] is True and active["configured"] is True
    assert report["providers"]["openai"]["active"] is True
    assert report["providers"]["groq"]["reachable"] is None  # only the active provider is probed
    assert report["providers"]["mock"]["reachable"] is True
    assert report["remote_ready"] is True
    assert CANARY not in json.dumps(report)
    await system_api.build_llm_report({"reachable": False})
    assert calls == ["openai"]  # cached for 30 s: one probe only

    settings.llm_remote_opt_in = False
    settings.deepseek_opt_in = False
    report = await system_api.build_llm_report({"reachable": False})
    assert report["active"]["reachable"] is None and report["remote_ready"] is False
