"""
Single place that turns configuration into an LLMProvider (LLM.md §1).

Scans choose their provider per run (FEATURES.md F4): Demo-mode scans always get
the offline mock so no model-written code can reach the host; every other scan
gets the provider chosen in Settings (llm/user_config.py). Nothing here mutates
global settings.

Remote providers (everything except Ollama and the offline mock) send project code and
findings off the machine, so every path that builds one - scans, the assistant, the
fallback chain - requires the explicit remote opt-in (enforced in build_provider itself).
"""
from __future__ import annotations

from typing import Any

from app.core.config import settings
from app.llm import user_config
from app.llm.catalog import (
    KIND_ANTHROPIC,
    KIND_MOCK,
    KIND_OLLAMA,
    KIND_OPENAI_COMPAT,
    get_spec,
)
from app.llm.provider import LLMProvider
from app.llm.providers.mock_provider import MockLLMProvider

OFFLINE_PROVIDERS = frozenset({"mock", "replay"})
LOCAL_PROVIDERS = frozenset({"ollama"})


class RemoteNotOptedInError(ValueError):
    """A remote provider was requested without the explicit opt-in."""


def build_provider(name: str | None = None, *, emitter: Any = None, client: Any = None) -> LLMProvider:
    """
    Build the provider called `name` (defaults to settings.llm_provider).

    Raises ValueError (never containing a key) when the provider is unknown or not usable
    (missing key/model/URL) and RemoteNotOptedInError for a remote provider without opt-in.
    """
    name = (name or settings.llm_provider or "mock").strip().lower()
    if name == "replay":
        name = "mock"
    spec = get_spec(name)
    if spec is None:
        raise ValueError(f"Unknown LLM provider '{name[:40]}'.")
    if spec.kind == KIND_MOCK:
        return MockLLMProvider()
    if spec.remote and not user_config.remote_opted_in():
        raise RemoteNotOptedInError(
            f"{spec.label} is a remote provider: tick the opt-in in Settings before project data "
            "is sent to it."
        )
    return provider_from_resolved(user_config.resolve(spec.id), client=client)


def provider_from_resolved(r: user_config.ResolvedProvider, *, client: Any = None) -> LLMProvider:
    """
    Construct the provider for already-resolved settings. No opt-in gate here: callers that
    send project data go through build_provider; the Settings "Test connection" button sends
    only a fixed harmless prompt and uses this directly.
    """
    spec = get_spec(r.id)
    if spec is None:
        raise ValueError(f"Unknown LLM provider '{r.id[:40]}'.")
    if spec.kind == KIND_MOCK:
        return MockLLMProvider()
    if r.key_required and not r.key_set:
        raise ValueError(f"{spec.label} needs an API key; add one in Settings.")

    if spec.kind == KIND_ANTHROPIC:
        from app.llm.providers.anthropic_provider import AnthropicProvider

        return AnthropicProvider(api_key=r.api_key, model_id=r.model)
    if spec.kind == KIND_OLLAMA:
        from app.llm.providers.ollama_provider import OllamaProvider

        return OllamaProvider(base_url=r.base_url, model_id=r.model, client=client)
    if spec.kind == KIND_OPENAI_COMPAT:
        if spec.id == "deepseek":
            from app.llm.providers.deepseek_provider import DeepSeekProvider

            return DeepSeekProvider(api_key=r.api_key, model_id=r.model, base_url=r.base_url, client=client)
        from app.llm.providers.openai_compatible_provider import OpenAICompatibleProvider

        return OpenAICompatibleProvider(
            api_key=r.api_key or None,
            model_id=r.model,
            base_url=r.base_url,
            provider_id=spec.id,
            client=client,
        )
    raise ValueError(f"Unsupported provider kind for '{spec.id}'.")


def plan_fallback_chain(primary: str | None = None) -> tuple[list[LLMProvider], list[dict[str, str]]]:
    """
    Build the ordered providers for a scan (primary + configured chain + mock last) and a
    list of {provider, reason} notes for every provider that had to be skipped, so the caller
    can tell the user instead of silently dropping them.
    """
    first = (primary or settings.llm_provider or "mock").strip().lower()
    if first in OFFLINE_PROVIDERS:
        return [MockLLMProvider()], []

    order: list[str] = []
    for item in [first, *user_config.fallback_chain()]:
        if item not in order:
            order.append(item)
    if "mock" not in order:
        order.append("mock")

    providers: list[LLMProvider] = []
    notes: list[dict[str, str]] = []
    for name in order:
        try:
            providers.append(build_provider(name))
        except RemoteNotOptedInError:
            notes.append({"provider": name, "reason": "remote providers need the opt-in in Settings"})
        except Exception as exc:  # noqa: BLE001 - reason shown to the user, never contains a key
            notes.append({"provider": name, "reason": str(exc)[:200]})
    if not providers:
        providers = [MockLLMProvider()]
    return providers, notes


def build_fallback_provider_with_notes(
    primary: str | None = None, *, emitter: Any = None
) -> tuple[LLMProvider, list[dict[str, str]]]:
    from app.llm.providers.fallback_provider import FallbackProvider

    providers, notes = plan_fallback_chain(primary)
    if len(providers) == 1:
        return providers[0], notes
    return FallbackProvider(providers=providers, emitter=emitter), notes


def build_fallback_provider(primary: str | None = None, *, emitter: Any = None) -> LLMProvider:
    """Ordered fallback chain; see plan_fallback_chain for skip rules."""
    return build_fallback_provider_with_notes(primary, emitter=emitter)[0]


def provider_name_for_scan(project_origin: str | None) -> str:
    """Demo fixtures are always scanned with the offline provider."""
    if project_origin == "demo_fixture":
        return "mock"
    return (settings.llm_provider or "mock").lower()


def is_offline_provider(provider: LLMProvider | None) -> bool:
    """
    Whether the CONFIGURED provider is the offline mock. For a fallback chain this is a
    static property of the chain's primary, never of the previous call, so behaviour that
    depends on it (canned fixer diffs) does not vary with call order.
    """
    if provider is None:
        return True
    configured = getattr(provider, "configured_offline", None)
    if isinstance(configured, bool):
        return configured
    return provider.descriptor.provider in OFFLINE_PROVIDERS


def providers_used(provider: LLMProvider | None) -> list[str]:
    """Provider ids that actually answered (or the one that will, before any call)."""
    if provider is None:
        return ["mock"]
    used = getattr(provider, "providers_used", None)
    if isinstance(used, list) and used:
        return list(used)
    return [provider.descriptor.provider]


def scan_mode_for(provider: LLMProvider | None) -> str:
    """
    Experience-mode id for a scan from what was actually built / used (FEATURES.md F4):
    any mock answer -> offline AI; only local Ollama -> local AI; otherwise live.
    """
    used = providers_used(provider)
    if any(u in OFFLINE_PROVIDERS for u in used):
        return "live_offline_ai"
    if all(u in LOCAL_PROVIDERS for u in used):
        return "live_local_ai"
    return "live"


def apply_llm_record(scan: Any, provider: LLMProvider | None, prompt_digest: str | None = None) -> None:
    """Stamp scan.llm (provider id + model id) and scan.mode from the provider. Demo scans keep 'demo'."""
    if provider is None:
        return
    previous = scan.llm or {}
    scan.llm = {
        "provider": provider.descriptor.provider,
        "model_id": provider.descriptor.model_id,
        "prompt_registry_digest": prompt_digest or previous.get("prompt_registry_digest"),
    }
    if getattr(scan, "mode", None) != "demo":
        scan.mode = scan_mode_for(provider)
