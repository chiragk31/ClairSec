"""
User-editable AI provider configuration (Settings -> AI provider).

Persisted as a small JSON file (`settings.llm_config_path`, default
~/.clairsec/llm_config.json) holding the selected provider, per-provider model and base
URL, the fallback chain, the remote-provider opt-in and the user's API keys.

Security properties (docs/SECURITY.md "LLM API key storage"):
- API keys are returned by NO read path: public views expose only `key_set` and a masked
  last-4 hint. Keys never reach logs, events, reports, prompts or error messages; every
  stored or env key is registered with the runtime redactor.
- The file is created owner-only (0600 on POSIX; best-effort ACL on Windows, the same
  mechanism as the auth token file) and replaced atomically (temp file + os.replace).
- Environment variables win over the file for keys.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from app.core.config import settings
from app.llm.catalog import CATALOG, ProviderSpec, get_spec, is_remote
from app.llm.redaction import register_secret

logger = logging.getLogger(__name__)

PLACEHOLDER_KEYS = frozenset({"test-mock-key"})
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,199}$")
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})
MAX_CHAIN = 6

# Settings fields that were set explicitly by the environment / .env at import time.
# Those win over the file for non-key settings as well.
_ENV_SET: frozenset[str] = frozenset(settings.model_fields_set)

_lock = threading.RLock()
_state: dict[str, Any] = {"providers": {}}
_loaded_from_disk = False


class ConfigError(ValueError):
    """A rejected configuration value. `field` names the offending input."""

    def __init__(self, field: str, message: str) -> None:
        self.field = field
        self.message = message
        super().__init__(f"{field}: {message}")


@dataclass(frozen=True)
class ResolvedProvider:
    id: str
    kind: str
    label: str
    base_url: str
    model: str
    api_key: str = ""
    key_source: str = "none"  # "env" | "saved" | "supplied" | "none"
    key_required: bool = True
    remote: bool = True

    @property
    def key_set(self) -> bool:
        return bool(self.api_key)


# ── validation ───────────────────────────────────────────────────────────────


def validate_base_url(raw: str) -> tuple[str, list[str]]:
    """Return (normalised url, warnings). Only http(s), no userinfo/query/fragment."""
    url = (raw or "").strip()
    if not url:
        raise ConfigError("base_url", "Base URL is required.")
    if len(url) > 500 or any(ord(c) < 33 for c in url):
        raise ConfigError("base_url", "Base URL contains invalid characters.")
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        parsed.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        raise ConfigError("base_url", "Base URL is not a valid URL.") from None
    if parsed.scheme not in ("http", "https") or not host:
        raise ConfigError("base_url", "Base URL must start with http:// or https://.")
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        raise ConfigError("base_url", "Base URL must not contain credentials; use the API key field.")
    if parsed.query or parsed.fragment:
        raise ConfigError("base_url", "Base URL must not contain a query string or fragment.")
    warnings: list[str] = []
    if parsed.scheme == "http" and host.lower() not in _LOCAL_HOSTS:
        warnings.append(
            "This URL uses plain http:// to a non-local host: your API key and project data "
            "would travel unencrypted."
        )
    return url.rstrip("/"), warnings


def validate_model(raw: str) -> str:
    model = (raw or "").strip()
    if not _MODEL_RE.match(model):
        raise ConfigError(
            "model", "Model id must be 1-200 characters: letters, digits and . _ : / @ + - only."
        )
    return model


def validate_key(raw: str) -> str:
    key = (raw or "").strip()
    if len(key) > 512 or any(ord(c) < 33 or ord(c) == 127 for c in key):
        raise ConfigError("api_key", "API key must be 1-512 printable characters with no spaces.")
    return key


def parse_chain(raw: Any) -> list[str]:
    if isinstance(raw, str):
        raw = [p for p in (x.strip().lower() for x in raw.split(",")) if p]
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise ConfigError("fallback_chain", "Fallback chain must be a list of provider ids.")
    chain: list[str] = []
    for item in raw:
        pid = item.strip().lower()
        if pid not in CATALOG:
            raise ConfigError("fallback_chain", f"Unknown provider '{pid[:40]}'.")
        if pid not in chain:
            chain.append(pid)
    if len(chain) > MAX_CHAIN:
        raise ConfigError("fallback_chain", f"At most {MAX_CHAIN} providers.")
    return chain


# ── keys ─────────────────────────────────────────────────────────────────────


def key_hint(key: str) -> str:
    """Masked hint: ellipsis plus the last four characters (nothing for very short keys)."""
    key = key or ""
    return f"…{key[-4:]}" if len(key) >= 8 else ("…" if key else "")


def _env_key(spec: ProviderSpec) -> str:
    candidates: list[str] = []
    if spec.id == "anthropic":
        candidates.append(settings.llm_api_key or "")
    if spec.id == "deepseek":
        candidates.append(settings.deepseek_api_key or "")
    candidates.extend(os.environ.get(name, "") for name in spec.env_keys)
    for c in candidates:
        c = (c or "").strip()
        if c and c not in PLACEHOLDER_KEYS:
            return c
    return ""


def _entry(pid: str) -> dict[str, Any]:
    return _state.get("providers", {}).get(pid) or {}


def key_for(pid: str) -> str:
    key, _src = key_and_source(pid)
    return key


def key_and_source(pid: str) -> tuple[str, str]:
    spec = get_spec(pid)
    if spec is None:
        return "", "none"
    env = _env_key(spec)
    if env:
        register_secret(env)
        return env, "env"
    saved = (_entry(spec.id).get("api_key") or "").strip()
    if saved:
        register_secret(saved)
        return saved, "saved"
    return "", "none"


# ── resolution ───────────────────────────────────────────────────────────────


def _default_model(spec: ProviderSpec) -> str:
    legacy = {
        "anthropic": settings.llm_model_id,
        "deepseek": settings.deepseek_model,
        "ollama": settings.ollama_model,
    }.get(spec.id)
    if legacy:
        return legacy
    return spec.suggested_models[0] if spec.suggested_models else ""


def _default_base_url(spec: ProviderSpec) -> str:
    legacy = {"deepseek": settings.deepseek_base_url, "ollama": settings.ollama_url}.get(spec.id)
    return legacy or spec.base_url


def resolve(pid: str | None = None, overrides: dict[str, str] | None = None) -> ResolvedProvider:
    """
    Effective settings for provider `pid` (default: the selected provider).
    `overrides` (model/base_url/api_key, already validated) apply on top without saving,
    used by Fetch models / Test connection for values the user has typed but not saved.
    """
    with _lock:
        spec = get_spec(pid or settings.llm_provider)
        if spec is None:
            raise ConfigError("provider", f"Unknown provider '{(pid or '')[:40]}'.")
        entry = dict(_entry(spec.id))
        ov = overrides or {}
        key, source = key_and_source(spec.id)
        if ov.get("api_key") and source != "env":
            key, source = ov["api_key"], "supplied"
            register_secret(key)
        return ResolvedProvider(
            id=spec.id,
            kind=spec.kind,
            label=spec.label,
            base_url=(ov.get("base_url") or entry.get("base_url") or _default_base_url(spec)).rstrip("/"),
            model=(ov.get("model") or entry.get("model") or _default_model(spec)),
            api_key=key,
            key_source=source,
            key_required=spec.key_required,
            remote=spec.remote,
        )


def remote_opted_in() -> bool:
    return bool(settings.llm_remote_opt_in or settings.deepseek_opt_in)


def fallback_chain() -> list[str]:
    return [p.strip().lower() for p in (settings.llm_fallback_chain or "").split(",") if p.strip()]


def is_ready(r: ResolvedProvider) -> bool:
    """Configured enough to be called: key present when required, model and URL present."""
    if r.kind == "mock":
        return True
    if r.key_required and not r.key_set:
        return False
    return bool(r.model and r.base_url)


# ── public (masked) view ─────────────────────────────────────────────────────


def public_provider_view(pid: str) -> dict[str, Any]:
    r = resolve(pid)
    return {
        "base_url": r.base_url,
        "model": r.model,
        "key_set": r.key_set,
        "key_hint": key_hint(r.api_key) if r.key_set else "",
        "key_source": r.key_source,
    }


def public_config() -> dict[str, Any]:
    from app.llm.catalog import catalog_public

    with _lock:
        provider = (settings.llm_provider or "mock").lower()
        if provider not in CATALOG:
            provider = "mock"
        return {
            "catalog": catalog_public(),
            "provider": provider,
            "providers": {pid: public_provider_view(pid) for pid in CATALOG},
            "fallback_chain": fallback_chain(),
            "remote_opt_in": remote_opted_in(),
            "persisted": _loaded_from_disk or config_path().exists(),
        }


# ── persistence ──────────────────────────────────────────────────────────────


def config_path() -> Path:
    return Path(settings.llm_config_path).expanduser()


def reset_state() -> None:
    """Forget in-memory state (tests)."""
    global _loaded_from_disk
    with _lock:
        _state.clear()
        _state["providers"] = {}
        _loaded_from_disk = False


def _sanitize(raw: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"providers": {}}
    if not isinstance(raw, dict):
        return out
    if isinstance(raw.get("provider"), str) and raw["provider"].strip().lower() in CATALOG:
        out["provider"] = raw["provider"].strip().lower()
    if "fallback_chain" in raw:
        try:
            out["fallback_chain"] = parse_chain(raw["fallback_chain"])
        except ConfigError:
            pass
    if isinstance(raw.get("remote_opt_in"), bool):
        out["remote_opt_in"] = raw["remote_opt_in"]
    provs = raw.get("providers")
    if isinstance(provs, dict):
        for pid, ent in provs.items():
            if pid not in CATALOG or not isinstance(ent, dict):
                continue
            clean: dict[str, str] = {}
            for field in ("base_url", "model", "api_key"):
                v = ent.get(field)
                if isinstance(v, str) and v.strip():
                    clean[field] = v.strip()
            if clean:
                out["providers"][pid] = clean
    return out


def _apply_to_settings() -> None:
    if "provider" in _state and "llm_provider" not in _ENV_SET:
        settings.llm_provider = _state["provider"]
    if "fallback_chain" in _state and "llm_fallback_chain" not in _ENV_SET:
        settings.llm_fallback_chain = ",".join(_state["fallback_chain"])
    if "remote_opt_in" in _state and "llm_remote_opt_in" not in _ENV_SET:
        settings.llm_remote_opt_in = _state["remote_opt_in"]


def load() -> bool:
    """Load the config file (if any) at startup. Never raises; never logs file content."""
    global _loaded_from_disk
    path = config_path()
    with _lock:
        if not path.exists():
            return False
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("LLM config file %s is unreadable; ignoring it.", path)
            return False
        _state.clear()
        _state.update(_sanitize(raw))
        _loaded_from_disk = True
        for ent in _state["providers"].values():
            register_secret(ent.get("api_key"))
        _apply_to_settings()
        return True


def _write_atomic(path: Path, text: str) -> None:
    from app.core.auth import _restrict_file_permissions

    path.parent.mkdir(parents=True, exist_ok=True)
    # mkstemp creates the file 0600 on POSIX; the ACL helper covers Windows best-effort.
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".llm_config.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        _restrict_file_permissions(Path(tmp))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save() -> None:
    with _lock:
        _write_atomic(config_path(), json.dumps({"version": 1, **_state}, indent=2, sort_keys=True))


# ── update ───────────────────────────────────────────────────────────────────


def update(body: dict[str, Any]) -> list[str]:
    """
    Validate and apply a PUT body, persist it, and return warnings.

    Body: provider (required), model, base_url, api_key ("" keeps the saved key),
    clear_key, fallback_chain, remote_opt_in. api_key/model/base_url apply to `provider`.
    """
    global _loaded_from_disk
    if not isinstance(body, dict):
        raise ConfigError("body", "Expected a JSON object.")
    provider = body.get("provider")
    if not isinstance(provider, str) or provider.strip().lower() not in CATALOG:
        raise ConfigError("provider", "Unknown provider id.")
    pid = provider.strip().lower()
    spec = CATALOG[pid]
    warnings: list[str] = []

    new_entry = dict(_entry(pid))
    if body.get("model") not in (None, ""):
        if not isinstance(body["model"], str):
            raise ConfigError("model", "Model must be a string.")
        new_entry["model"] = validate_model(body["model"])
    if body.get("base_url") not in (None, ""):
        if not isinstance(body["base_url"], str):
            raise ConfigError("base_url", "Base URL must be a string.")
        if spec.kind in ("mock", "anthropic"):
            raise ConfigError("base_url", f"{spec.label} does not use a custom base URL.")
        url, warnings = validate_base_url(body["base_url"])
        new_entry["base_url"] = url
    elif spec.kind == "openai_compat" and pid == "custom" and not _entry(pid).get("base_url"):
        raise ConfigError("base_url", "Base URL is required for a custom provider.")
    if body.get("api_key") not in (None, ""):
        if not isinstance(body["api_key"], str):
            raise ConfigError("api_key", "API key must be a string.")
        if spec.kind in ("mock",):
            raise ConfigError("api_key", "The offline demo provider does not use a key.")
        new_entry["api_key"] = validate_key(body["api_key"])
    if body.get("clear_key") is True:
        new_entry.pop("api_key", None)
    chain = parse_chain(body["fallback_chain"]) if "fallback_chain" in body else None
    opt_in = body.get("remote_opt_in")
    if opt_in is not None and not isinstance(opt_in, bool):
        raise ConfigError("remote_opt_in", "remote_opt_in must be true or false.")

    if spec.remote and spec.key_required and not (new_entry.get("api_key") or _env_key(spec)):
        raise ConfigError("api_key", f"{spec.label} needs an API key before it can be selected.")

    with _lock:
        if new_entry:
            _state["providers"][pid] = new_entry
        else:
            _state["providers"].pop(pid, None)
        _state["provider"] = pid
        if chain is not None:
            _state["fallback_chain"] = chain
        if opt_in is not None:
            _state["remote_opt_in"] = opt_in
        save()
        _loaded_from_disk = True
        if new_entry.get("api_key"):
            register_secret(new_entry["api_key"])
        # Runtime effect: the next scan picks these up (nothing is global per scan).
        settings.llm_provider = pid
        if chain is not None:
            settings.llm_fallback_chain = ",".join(chain)
        if opt_in is not None:
            settings.llm_remote_opt_in = opt_in
            settings.deepseek_opt_in = opt_in
    if is_remote(pid) and not remote_opted_in():
        warnings.append("Remote providers are not used until you tick the opt-in box.")
    return warnings
