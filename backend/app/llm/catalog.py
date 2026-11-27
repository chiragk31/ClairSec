"""
Provider catalog (LLM.md §1): the fixed set of AI providers a user can pick in Settings.

The catalog only describes *how to reach* a provider (kind, default endpoint, whether a
key is needed). Suggested models are generic starting points; the user can always type
any model id, and the live model list comes from the provider's own /models endpoint.
"""
from __future__ import annotations

from dataclasses import dataclass, field

KIND_ANTHROPIC = "anthropic"
KIND_OPENAI_COMPAT = "openai_compat"
KIND_OLLAMA = "ollama"
KIND_MOCK = "mock"

LOCAL_KINDS = frozenset({KIND_OLLAMA, KIND_MOCK})


@dataclass(frozen=True)
class ProviderSpec:
    id: str
    label: str
    kind: str
    base_url: str = ""
    key_required: bool = True
    suggested_models: tuple[str, ...] = ()
    docs_hint: str = ""
    # Extra environment variables that may carry this provider's key (first non-empty wins).
    env_keys: tuple[str, ...] = field(default_factory=tuple)
    base_url_editable: bool = False

    @property
    def remote(self) -> bool:
        """Remote providers send project code and findings off this machine."""
        return self.kind not in LOCAL_KINDS

    def public(self) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "kind": self.kind,
            "base_url": self.base_url,
            "key_required": self.key_required,
            "suggested_models": list(self.suggested_models),
            "docs_hint": self.docs_hint,
            "remote": self.remote,
            "base_url_editable": self.base_url_editable,
        }


_SPECS: tuple[ProviderSpec, ...] = (
    ProviderSpec(
        "anthropic", "Anthropic", KIND_ANTHROPIC,
        base_url="https://api.anthropic.com",
        suggested_models=("claude-opus-5",),
        docs_hint="Create a key in the Anthropic Console.",
        env_keys=("LLM_API_KEY", "ANTHROPIC_API_KEY"),
    ),
    ProviderSpec(
        "openai", "OpenAI", KIND_OPENAI_COMPAT,
        base_url="https://api.openai.com/v1",
        docs_hint="Create a key on the OpenAI platform; use Fetch models to list what it can access.",
        env_keys=("OPENAI_API_KEY",),
    ),
    ProviderSpec(
        "gemini", "Google Gemini", KIND_OPENAI_COMPAT,
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        docs_hint="Use a Google AI Studio key (OpenAI-compatible endpoint).",
        env_keys=("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    ),
    ProviderSpec(
        "deepseek", "DeepSeek", KIND_OPENAI_COMPAT,
        base_url="https://api.deepseek.com",
        suggested_models=("deepseek-chat", "deepseek-reasoner"),
        docs_hint="Create a key on the DeepSeek platform.",
        env_keys=("DEEPSEEK_API_KEY",),
    ),
    ProviderSpec(
        "groq", "Groq", KIND_OPENAI_COMPAT,
        base_url="https://api.groq.com/openai/v1",
        docs_hint="Create a key in the Groq console.",
        env_keys=("GROQ_API_KEY",),
    ),
    ProviderSpec(
        "openrouter", "OpenRouter", KIND_OPENAI_COMPAT,
        base_url="https://openrouter.ai/api/v1",
        docs_hint="One key, many upstream models; model ids look like vendor/model.",
        env_keys=("OPENROUTER_API_KEY",),
    ),
    ProviderSpec(
        "mistral", "Mistral", KIND_OPENAI_COMPAT,
        base_url="https://api.mistral.ai/v1",
        docs_hint="Create a key in La Plateforme.",
        env_keys=("MISTRAL_API_KEY",),
    ),
    ProviderSpec(
        "together", "Together", KIND_OPENAI_COMPAT,
        base_url="https://api.together.xyz/v1",
        docs_hint="Create a key in the Together dashboard.",
        env_keys=("TOGETHER_API_KEY",),
    ),
    ProviderSpec(
        "xai", "xAI", KIND_OPENAI_COMPAT,
        base_url="https://api.x.ai/v1",
        docs_hint="Create a key in the xAI console.",
        env_keys=("XAI_API_KEY",),
    ),
    ProviderSpec(
        "ollama", "Ollama (local)", KIND_OLLAMA,
        base_url="http://127.0.0.1:11434",
        key_required=False,
        suggested_models=("llama3.2",),
        docs_hint="Runs on this machine; nothing leaves it. Pull a model with `ollama pull`.",
        base_url_editable=True,
    ),
    ProviderSpec(
        "custom", "Custom OpenAI-compatible", KIND_OPENAI_COMPAT,
        base_url="",
        key_required=False,
        docs_hint="Any server exposing /chat/completions (vLLM, LM Studio, LiteLLM proxy, ...). Key optional.",
        base_url_editable=True,
    ),
    ProviderSpec(
        "mock", "Offline demo", KIND_MOCK,
        base_url="",
        key_required=False,
        docs_hint="Deterministic offline intelligence. Not a real model; scans are labelled offline AI.",
    ),
)

CATALOG: dict[str, ProviderSpec] = {s.id: s for s in _SPECS}


def get_spec(provider_id: str | None) -> ProviderSpec | None:
    return CATALOG.get((provider_id or "").strip().lower())


def is_remote(provider_id: str | None) -> bool:
    spec = get_spec(provider_id)
    # Unknown ids are treated as remote so the opt-in gate is never bypassed by a typo.
    return True if spec is None else spec.remote


def catalog_public() -> list[dict]:
    return [s.public() for s in _SPECS]
