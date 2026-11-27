"""System preflight and experience mode APIs (FEATURES.md F0, F1, F4)."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import anyio
from fastapi import APIRouter, HTTPException
import httpx
from pydantic import BaseModel, ConfigDict

from app.core.config import settings
from app.llm import diagnostics, user_config
from app.llm.catalog import CATALOG, get_spec
from app.database.client import get_database
from app.isolation.docker_manager import DockerManager

router = APIRouter()


def _check_git_sync() -> dict:
    git_bin = shutil.which("git")
    if not git_bin:
        return {"available": False, "version": None}
    try:
        res = subprocess.run([git_bin, "--version"], capture_output=True, text=True, timeout=3)
        if res.returncode == 0:
            return {"available": True, "version": res.stdout.strip()}
    except Exception:  # noqa: BLE001
        pass
    return {"available": False, "version": None}


def _check_disk_sync(workspace_root_str: str) -> dict:
    try:
        path = Path(os.path.expanduser(workspace_root_str or "~/.clairsec/workspaces")).resolve()
        path.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(path)
        return {
            "workspace_root": str(path),
            "free_bytes": usage.free,
            "free_gb": round(usage.free / (1024 ** 3), 2),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "workspace_root": str(workspace_root_str),
            "free_bytes": 0,
            "free_gb": 0.0,
            "error": str(exc),
        }


async def _check_ollama(url: str, required_model: str | None = None) -> dict:
    req_model = required_model or getattr(settings, "ollama_model", "llama3.2")
    try:
        async with httpx.AsyncClient(timeout=1.0) as client:
            resp = await client.get(f"{url.rstrip('/')}/api/tags")
            if resp.status_code == 200:
                data = resp.json()
                models = [m.get("name") for m in data.get("models", []) if isinstance(m, dict)]
                model_ready = False
                if req_model:
                    model_ready = any(
                        m == req_model
                        or str(m).startswith(f"{req_model}:")
                        or str(req_model).startswith(f"{m}:")
                        for m in models
                        if m
                    )
                else:
                    model_ready = True
                return {
                    "reachable": True,
                    "model_ready": model_ready,
                    "required_model": req_model,
                    "models": models,
                    "url": url,
                    "error": None if model_ready else f"Required model '{req_model}' not found in Ollama tags.",
                }
            return {
                "reachable": False,
                "model_ready": False,
                "required_model": req_model,
                "url": url,
                "error": f"Ollama returned HTTP {resp.status_code}",
            }
    except Exception as exc:  # noqa: BLE001
        return {
            "reachable": False,
            "model_ready": False,
            "required_model": req_model,
            "url": url,
            "error": str(exc),
        }


def _resolve_experience_mode(
    docker_ready: bool,
    key_configured: bool,
    ollama_ready: bool | None = None,
    provider: str = "mock",
    *,
    ollama_reachable: bool | None = None,
) -> dict:
    """Compute active experience mode per FEATURES.md F4."""
    has_ollama = ollama_ready if ollama_ready is not None else (ollama_reachable or False)
    if docker_ready and (key_configured and provider != "mock"):
        return {
            "id": "live",
            "label": "LIVE",
            "reason": "Docker isolation is ready and cloud LLM provider is configured.",
        }
    if docker_ready and has_ollama:
        return {
            "id": "live_local_ai",
            "label": "LIVE · LOCAL AI",
            "reason": "Docker isolation is ready and local Ollama model is available.",
        }
    if docker_ready:
        return {
            "id": "live_offline_ai",
            "label": "LIVE · OFFLINE AI",
            "reason": "Docker isolation is ready with local offline mock/replay intelligence.",
        }
    return {
        "id": "demo",
        "label": "DEMO APP",
        "reason": "Docker is unavailable. Scans run against bundled demo apps via trusted fixture isolation.",
    }


async def get_system_mode() -> dict:
    """One shared mode-resolution function for /system/mode and /system/preflight (Audit defect A7)."""
    try:
        manager = await anyio.to_thread.run_sync(DockerManager)
        docker_report = await anyio.to_thread.run_sync(manager.preflight)
        docker_ready = bool(docker_report.get("ready"))
    except Exception:  # noqa: BLE001
        docker_ready = False

    ollama_cfg = user_config.resolve("ollama")
    ollama_report = await _check_ollama(ollama_cfg.base_url, ollama_cfg.model)

    return _resolve_experience_mode(
        docker_ready=docker_ready,
        key_configured=_remote_ready(),
        ollama_ready=bool(ollama_report.get("model_ready")),
        provider=settings.llm_provider,
    )


def _active() -> user_config.ResolvedProvider:
    return user_config.resolve(settings.llm_provider if get_spec(settings.llm_provider) else "mock")


def _remote_ready() -> bool:
    """A remote provider is selected, fully configured, and the user opted in to using it."""
    r = _active()
    return bool(r.remote and user_config.is_ready(r) and user_config.remote_opted_in())


async def build_llm_report(ollama_report: dict) -> dict:
    """
    LLM section of /system/preflight, built from the same resolution code scans and the
    Settings endpoints use. `configured` = usable settings exist. `reachable` = a real, short,
    cached (30 s) probe; None means not probed (e.g. a remote provider without opt-in).
    Only booleans and a masked hint are reported, never a key.
    """
    r = _active()
    opted_in = user_config.remote_opted_in()

    if r.kind == "mock":
        active_reach: dict = {"reachable": True, "error_class": None}
    elif r.kind == "ollama":
        active_reach = {"reachable": bool(ollama_report.get("reachable")), "error_class": None}
    elif not user_config.is_ready(r) or not opted_in:
        active_reach = {"reachable": None, "error_class": None}
    else:
        active_reach = await diagnostics.probe_reachability(r)

    active = {
        "provider": r.id,
        "label": r.label,
        "kind": r.kind,
        "model": r.model,
        "base_url": r.base_url if r.kind != "mock" else "",
        "key_set": r.key_set,
        "key_hint": user_config.key_hint(r.api_key) if r.key_set else "",
        "key_source": r.key_source,
        "key_required": r.key_required,
        "remote": r.remote,
        "opted_in": opted_in,
        "configured": user_config.is_ready(r),
        **active_reach,
    }

    providers: dict[str, dict] = {}
    for pid, spec in CATALOG.items():
        res = user_config.resolve(pid)
        entry: dict = {
            "configured": True if spec.kind == "ollama" else user_config.is_ready(res),
            "key_set": res.key_set,
            "active": r.id == pid,
            "opted_in": opted_in if spec.remote else None,
        }
        if pid == r.id:
            entry["reachable"] = active_reach["reachable"]
        elif spec.kind == "mock":
            entry["reachable"] = True
        elif spec.kind == "ollama":
            entry["reachable"] = bool(ollama_report.get("reachable"))
        else:
            entry["reachable"] = None  # not probed: only the active provider is contacted
        if spec.kind == "ollama":
            entry["model_ready"] = bool(ollama_report.get("model_ready"))
        providers[pid] = entry
    providers["mock"]["active"] = settings.llm_provider in ("mock", "replay")

    return {
        "provider": settings.llm_provider,
        "model": r.model,
        "key_configured": r.key_set,
        "remote_ready": bool(r.remote and user_config.is_ready(r) and opted_in),
        "fallback_chain": user_config.fallback_chain(),
        "deepseek_opt_in": opted_in,
        "remote_opt_in": opted_in,
        "active": active,
        "providers": providers,
    }


@router.get("/system/preflight")
async def preflight() -> dict:
    """Report full system readiness and environment diagnostics. Never fails; problems are returned as data."""
    from app.database.client import storage_fallback_reason, storage_mode

    if storage_mode() == "memory":
        # Running on the in-memory fallback: usable, but nothing survives a restart.
        mongo = {
            "ok": False,
            "fallback": "memory",
            "error": storage_fallback_reason() or "MongoDB is not reachable.",
        }
    else:
        try:
            await get_database().command("ping")
            mongo = {"ok": True, "fallback": None, "error": None}
        except Exception as exc:  # noqa: BLE001
            mongo = {"ok": False, "fallback": None, "error": f"MongoDB is not reachable: {exc}"}

    try:
        manager = await anyio.to_thread.run_sync(DockerManager)
        docker_report = await anyio.to_thread.run_sync(manager.preflight)
    except Exception as exc:  # noqa: BLE001 — preflight never fails; problems are data
        docker_report = {"daemon_reachable": False, "ready": False, "hint": str(exc)}

    # Ollama reachability & model tag
    ollama_cfg = user_config.resolve("ollama")
    ollama_report = await _check_ollama(ollama_cfg.base_url, ollama_cfg.model)

    # LLM configuration: booleans and masked hints only, NEVER a key.
    llm_report = await build_llm_report(ollama_report)
    key_configured = bool(llm_report["remote_ready"])

    # Git availability and version
    git_report = await anyio.to_thread.run_sync(_check_git_sync)

    # Free disk in WORKSPACE_ROOT
    disk_report = await anyio.to_thread.run_sync(_check_disk_sync, settings.workspace_root)

    # Experience mode computation using shared logic
    docker_ready = bool(docker_report.get("ready"))
    mode_report = _resolve_experience_mode(
        docker_ready=docker_ready,
        key_configured=key_configured,
        ollama_ready=bool(ollama_report.get("model_ready")),
        provider=settings.llm_provider,
    )

    return {
        "ready": bool(mongo["ok"] and docker_ready),
        "storage": "memory" if mongo.get("fallback") == "memory" else "mongodb",
        "mongodb": mongo,
        "docker": docker_report,
        "llm": llm_report,
        "ollama": ollama_report,
        "git": git_report,
        "disk": disk_report,
        "mode": mode_report,
    }


@router.get("/system/mode")
async def get_mode() -> dict:
    """Return the computed experience mode (F4) via the shared resolution function."""
    return await get_system_mode()




# -- AI provider configuration (Settings) ------------------------------------


class LLMConfigUpdate(BaseModel):
    """PUT /system/llm/config. api_key is typed loosely so validation errors never echo it."""

    model_config = ConfigDict(extra="forbid")

    provider: str
    model: str | None = None
    base_url: str | None = None
    api_key: object | None = None  # "" or null keeps the saved key
    clear_key: bool = False
    fallback_chain: list[str] | None = None
    remote_opt_in: bool | None = None

    def __repr_args__(self):  # never show the key in reprs or logs
        return [(k, v) for k, v in super().__repr_args__() if k != "api_key"]


class LLMProbeRequest(BaseModel):
    """POST /system/llm/models and /system/llm/test. Unsaved values override saved ones."""

    model_config = ConfigDict(extra="forbid")

    provider: str | None = None
    model: str | None = None
    base_url: str | None = None
    api_key: object | None = None

    def __repr_args__(self):
        return [(k, v) for k, v in super().__repr_args__() if k != "api_key"]


class LegacyLLMUpdate(BaseModel):
    """Deprecated PUT /system/llm body; an alias of PUT /system/llm/config."""

    model_config = ConfigDict(extra="forbid")

    llm_provider: str | None = None
    deepseek_opt_in: bool | None = None
    llm_fallback_chain: str | None = None


def _config_error(exc: user_config.ConfigError) -> HTTPException:
    return HTTPException(status_code=422, detail={"field": exc.field, "message": exc.message})


def _overrides(body: LLMProbeRequest) -> tuple[str, dict[str, str]]:
    pid = (body.provider or settings.llm_provider or "mock").strip().lower()
    if pid not in CATALOG:
        raise user_config.ConfigError("provider", "Unknown provider id.")
    ov: dict[str, str] = {}
    if body.model:
        ov["model"] = user_config.validate_model(body.model)
    if body.base_url:
        if CATALOG[pid].kind in ("mock", "anthropic"):
            raise user_config.ConfigError("base_url", f"{CATALOG[pid].label} does not use a custom base URL.")
        ov["base_url"], _ = user_config.validate_base_url(body.base_url)
    if body.api_key not in (None, ""):
        if not isinstance(body.api_key, str):
            raise user_config.ConfigError("api_key", "API key must be a string.")
        ov["api_key"] = user_config.validate_key(body.api_key)
    return pid, ov


@router.get("/system/llm/config")
async def get_llm_config() -> dict:
    """Catalog plus the current selection. Keys are never returned: only key_set and a masked hint."""
    return user_config.public_config()


@router.put("/system/llm/config")
async def put_llm_config(body: LLMConfigUpdate) -> dict:
    payload = body.model_dump(exclude_none=True)
    try:
        warnings = user_config.update(payload)
    except user_config.ConfigError as exc:
        raise _config_error(exc) from None
    except OSError:
        raise HTTPException(
            status_code=500,
            detail={"field": "file", "message": "Could not save the AI provider settings file."},
        ) from None
    out = user_config.public_config()
    out["warnings"] = warnings
    return out


@router.post("/system/llm/models")
async def fetch_llm_models(body: LLMProbeRequest) -> dict:
    """List model ids from the provider (short timeout). Errors are classified and key-free."""
    try:
        pid, ov = _overrides(body)
    except user_config.ConfigError as exc:
        raise _config_error(exc) from None
    r = user_config.resolve(pid, ov)
    try:
        result = await diagnostics.list_models(r)
    except Exception as exc:  # noqa: BLE001
        from app.llm import errors as llm_errors

        return {
            "ok": False,
            "provider": r.id,
            "models": [],
            "error_class": llm_errors.classify_exception(exc),
            "message": llm_errors.scrub(str(exc), r.api_key),
        }
    return {"ok": True, "provider": r.id, **result}


@router.post("/system/llm/test")
async def test_llm_connection(body: LLMProbeRequest) -> dict:
    """Send one tiny harmless completion with the saved or supplied settings."""
    try:
        pid, ov = _overrides(body)
    except user_config.ConfigError as exc:
        raise _config_error(exc) from None
    return await diagnostics.test_connection(user_config.resolve(pid, ov))


@router.put("/system/llm", deprecated=True)
async def update_llm_settings(body: LegacyLLMUpdate) -> dict:
    """Deprecated alias of PUT /system/llm/config (provider, opt-in and fallback chain only)."""
    provider = (body.llm_provider or settings.llm_provider or "mock").strip().lower()
    if provider == "replay":
        provider = "mock"
    payload: dict = {"provider": provider}
    if body.deepseek_opt_in is not None:
        payload["remote_opt_in"] = body.deepseek_opt_in
    if body.llm_fallback_chain is not None:
        payload["fallback_chain"] = body.llm_fallback_chain
    try:
        user_config.update(payload)
    except user_config.ConfigError as exc:
        raise _config_error(exc) from None
    return {
        "llm_provider": settings.llm_provider,
        "deepseek_opt_in": user_config.remote_opted_in(),
        "llm_fallback_chain": settings.llm_fallback_chain,
    }
