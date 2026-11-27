"""
Per-project environment variable validation, secret masking, auto-detection,
and truthful isolation failure classification (Issue 13).
"""
from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

ENV_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
MAX_ENV_ENTRIES = 32
MAX_ENV_VALUE_LEN = 4096

_SECRET_KEY_TOKENS = (
    "KEY", "TOKEN", "SECRET", "PASSWORD", "PWD", "CREDENTIAL", "AUTH",
    "DSN", "URL", "URI", "DATABASE", "STRIPE", "PRIVATE", "CERT", "SALT",
    "COOKIE", "SESSION", "BEARER", "CONN",
)

MASK = "•" * 8  # "••••••••"; the Flutter client sends this back to mean "unchanged"

# Explicit non-secret allowlist: only these keys, or plain boolean/small-integer
# literals, are ever shown unmasked in an API response. Everything else is masked.
SAFE_ENV_KEYS = frozenset(
    {
        "DEBUG", "LOG_LEVEL", "ENV", "ENVIRONMENT", "APP_ENV", "PORT", "HOST",
        "TZ", "LANG", "WORKERS", "PYTHONUNBUFFERED", "NYANIFY_LAB",
    }
)
_SAFE_LITERAL_RE = re.compile(r"^(true|false|yes|no|on|off|\d{1,5})$", re.IGNORECASE)
_URL_PASSWORD_RE = re.compile(r"://[^:/@\s]*:([^@\s]+)@")
MIN_REDACT_LEN = 4

# Log patterns
_REQUIRES_KV_RE = re.compile(r"requires\s+([A-Z_][A-Z0-9_]*)\s*=\s*([^\s'\",;]+)", re.IGNORECASE)
_KEY_ERROR_RE = re.compile(r"KeyError:\s*['\"]([A-Z_][A-Z0-9_]*)['\"]")
_MISSING_ENV_RE = re.compile(
    r"(?:missing|unset|required)\s+(?:env(?:ironment)?\s+var(?:iable)?s?\s*:?\s*)['\"]?([A-Z_][A-Z0-9_]*)['\"]?",
    re.IGNORECASE,
)
_ENV_EXAMPLE_RE = re.compile(r"^([A-Z_][A-Z0-9_]*)\s*=\s*(.*)$")


def is_secret_env_key(key: str) -> bool:
    """Return True if an environment variable name looks like a secret."""
    upper = key.upper()
    return any(tok in upper for tok in _SECRET_KEY_TOKENS)


def validate_env_vars(env_vars: dict[str, Any]) -> dict[str, str]:
    """Validate per-project environment variables (key regex, max 32, value cap)."""
    if len(env_vars) > MAX_ENV_ENTRIES:
        raise ValueError(f"At most {MAX_ENV_ENTRIES} environment variables are allowed per project.")
    cleaned: dict[str, str] = {}
    for raw_k, raw_v in env_vars.items():
        k = str(raw_k).strip()
        if not ENV_KEY_RE.match(k):
            raise ValueError(
                f"Invalid environment variable key '{k}': must match [A-Z_][A-Z0-9_]*."
            )
        v = "" if raw_v is None else str(raw_v)
        if len(v) > MAX_ENV_VALUE_LEN:
            raise ValueError(
                f"Value for '{k}' exceeds {MAX_ENV_VALUE_LEN} characters."
            )
        cleaned[k] = v
    return cleaned


def is_safe_env_value(key: str, value: str) -> bool:
    """True only for the explicit non-secret allowlist (never for secret-looking keys)."""
    if is_secret_env_key(key):
        return False
    return key.upper() in SAFE_ENV_KEYS or bool(_SAFE_LITERAL_RE.match(value or ""))


def mask_env_vars(env_vars: dict[str, str] | None) -> dict[str, str]:
    """Mask environment variable values for API/UI display (mask by default).

    Only allowlisted keys or plain boolean/integer literals are returned in clear.
    """
    if not env_vars:
        return {}
    return {
        k: (v if (not v or is_safe_env_value(k, v)) else MASK)
        for k, v in env_vars.items()
    }


def _redactable_values(env_vars: dict[str, str] | None) -> list[tuple[str, str]]:
    """Every configured value (len >= 4) that must never reach a log/DB/response."""
    pairs: dict[str, str] = {}
    for k, v in (env_vars or {}).items():
        if not isinstance(v, str) or len(v) < MIN_REDACT_LEN:
            continue
        # Harmless literals (true/8000) would mangle logs; secret-looking keys always count.
        if not is_secret_env_key(k) and _SAFE_LITERAL_RE.match(v):
            continue
        pairs.setdefault(v, k)
        # The password inside a connection string must also vanish on its own.
        for m in _URL_PASSWORD_RE.finditer(v):
            if len(m.group(1)) >= MIN_REDACT_LEN:
                pairs.setdefault(m.group(1), k)
    return sorted(pairs.items(), key=lambda kv: len(kv[0]), reverse=True)


def redact_project_env_values(text: str, env_vars: dict[str, str] | None) -> str:
    """Value-based scrub of EVERY configured env value (len >= 4), whatever its key name."""
    if not text or not env_vars:
        return text
    out = text
    for v, k in _redactable_values(env_vars):
        out = out.replace(v, f"<redacted:{k}>")
    return out


def scrub_isolation_text(text: str | None, env_vars: dict[str, str] | None = None) -> str:
    """Project-env value redaction followed by the general C5.2 secret scrubber.

    Apply to anything about a target container that is logged, persisted or returned.
    """
    if not text:
        return text or ""
    from app.llm.redaction import redact_secrets  # lazy: avoid import cycles

    return redact_secrets(redact_project_env_values(text, env_vars))


def sanitize_suggested_env_vars(
    suggestions: list[dict[str, Any]] | None,
    env_vars: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return suggestions that are safe to persist or return from an API.

    Values for secret-looking keys are dropped (the user must type them), and every
    other value goes through the project-env + C5.2 scrubbers.
    """
    out: list[dict[str, Any]] = []
    for item in suggestions or []:
        if not isinstance(item, dict):
            continue
        clean = dict(item)
        name = str(clean.get("name", ""))
        value = str(clean.get("suggested_value") or "")
        if value and is_secret_env_key(name):
            clean["suggested_value"] = ""
            clean["value_hidden"] = True
        else:
            clean["suggested_value"] = scrub_isolation_text(value, env_vars)
        out.append(clean)
    return out


def detect_env_vars_from_logs(logs: str | None) -> list[dict[str, Any]]:
    """Extract required environment variable hints from container crash logs."""
    if not logs:
        return []
    found: dict[str, dict[str, Any]] = {}

    for m in _REQUIRES_KV_RE.finditer(logs):
        name = m.group(1).upper()
        val = m.group(2).strip().strip("'\"")
        found[name] = {
            "name": name,
            "suggested_value": val,
            "source": "crash_log",
            "required": True,
        }

    for m in _KEY_ERROR_RE.finditer(logs):
        name = m.group(1)
        if name not in found:
            found[name] = {
                "name": name,
                "suggested_value": "",
                "source": "crash_log_keyerror",
                "required": True,
            }

    for m in _MISSING_ENV_RE.finditer(logs):
        name = m.group(1).upper()
        if name not in found:
            found[name] = {
                "name": name,
                "suggested_value": "",
                "source": "crash_log",
                "required": True,
            }

    return sanitize_suggested_env_vars(list(found.values()))


def detect_env_vars_from_source(project_dir: Path | str) -> list[dict[str, Any]]:
    """Statically detect env var hints from .env.example, AST os.environ/os.getenv, and BaseSettings."""
    root = Path(project_dir)
    if not root.exists():
        return []

    found: dict[str, dict[str, Any]] = {}

    # 1. .env.example / .env.sample
    for fname in (".env.example", ".env.sample"):
        fpath = root / fname
        if fpath.is_file():
            try:
                for line in fpath.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    m = _ENV_EXAMPLE_RE.match(line)
                    if m:
                        name, val = m.group(1), m.group(2).strip().strip("'\"")
                        found.setdefault(
                            name,
                            {
                                "name": name,
                                "suggested_value": val,
                                "source": fname,
                                "required": False,
                            },
                        )
            except Exception:
                pass

    # 2. Python AST scan
    for py_file in sorted(root.rglob("*.py")):
        if any(p.startswith(".") or p in ("venv", ".venv", "__pycache__", "node_modules") for p in py_file.relative_to(root).parts):
            continue
        try:
            src = py_file.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(src)
        except Exception:
            continue

        # Check literal "requires NAME=value" hints in source strings
        for m in _REQUIRES_KV_RE.finditer(src):
            name = m.group(1).upper()
            val = m.group(2).strip().strip("'\"")
            found[name] = {
                "name": name,
                "suggested_value": val,
                "source": py_file.name,
                "required": True,
            }

        for node in ast.walk(tree):
            # os.environ["NAME"]
            if (
                isinstance(node, ast.Subscript)
                and isinstance(node.value, ast.Attribute)
                and node.value.attr == "environ"
                and isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, str)
                and ENV_KEY_RE.match(node.slice.value)
            ):
                found.setdefault(
                    node.slice.value,
                    {"name": node.slice.value, "suggested_value": "", "source": py_file.name, "required": True},
                )
            # os.getenv("NAME") or os.environ.get("NAME")
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                is_env_get = (
                    (node.func.attr == "getenv" and isinstance(node.func.value, ast.Name) and node.func.value.id == "os")
                    or (node.func.attr == "get" and isinstance(node.func.value, ast.Attribute) and node.func.value.attr == "environ")
                )
                if (
                    is_env_get
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                    and ENV_KEY_RE.match(node.args[0].value)
                    and len(node.args) == 1
                ):
                    found.setdefault(
                        node.args[0].value,
                        {"name": node.args[0].value, "suggested_value": "", "source": py_file.name, "required": False},
                    )
            # pydantic BaseSettings fields without defaults
            elif isinstance(node, ast.ClassDef):
                base_names = {
                    (b.id if isinstance(b, ast.Name) else b.attr if isinstance(b, ast.Attribute) else "")
                    for b in node.bases
                }
                if "BaseSettings" in base_names:
                    for item in node.body:
                        if isinstance(item, ast.AnnAssign) and item.value is None and isinstance(item.target, ast.Name):
                            var_name = item.target.id.upper()
                            if ENV_KEY_RE.match(var_name):
                                found.setdefault(
                                    var_name,
                                    {"name": var_name, "suggested_value": "", "source": py_file.name, "required": True},
                                )

    return sanitize_suggested_env_vars(list(found.values()))


def classify_isolation_failure(
    error_msg: str,
    target_logs: str | None = None,
    *,
    container_exited: bool = False,
) -> tuple[str, str, str]:
    """
    Classify isolation failure into:
      - build_failed
      - app_crashed_on_startup
      - network_or_proxy_error
      - app_not_listening

    Returns (failure_class, last_exception_line, fix_hint).
    """
    err_lower = (error_msg or "").lower()
    logs_str = (target_logs or "").strip()
    log_lines = [ln.strip() for ln in logs_str.splitlines() if ln.strip()]

    # Find last meaningful exception/error line (prefer actual exception over generic "Exiting.")
    last_exc = ""
    for ln in reversed(log_lines):
        if any(k in ln for k in ("HTTPException", "Error", "Exception", "requires ", "Traceback")):
            last_exc = ln
            break
    if not last_exc:
        for ln in reversed(log_lines):
            if any(k in ln for k in ("failed", "Exiting")):
                last_exc = ln
                break
    if not last_exc and log_lines:
        last_exc = log_lines[-1]

    if "build" in err_lower or "pip install" in err_lower or "dockerfile" in err_lower:
        return (
            "build_failed",
            last_exc or error_msg.splitlines()[0],
            "Docker image build failed. Check dependency versions, missing system libraries, or the build log.",
        )

    if "proxy" in err_lower and ("failed to start" in err_lower or "network" in err_lower):
        return (
            "network_or_proxy_error",
            last_exc or error_msg.splitlines()[0],
            "Scanner proxy or internal Docker network failed to start. Check Docker Desktop status.",
        )

    has_crash_trace = any(
        k in logs_str
        for k in ("Traceback", "Application startup failed", "HTTPException", "KeyError:", "ValidationError", "ModuleNotFoundError", "ImportError")
    )
    if container_exited or has_crash_trace:
        detected = detect_env_vars_from_logs(logs_str)
        if detected:
            names = ", ".join(
                f"{d['name']}={d['suggested_value']}" if d.get("suggested_value") else d["name"]
                for d in detected[:4]
            )
            hint = f"The app crashed on startup because it expects environment variable(s): {names}. Add them under Environment and retry."
        else:
            hint = "The target app exited during startup. Check the last exception line in the container logs below."
        return ("app_crashed_on_startup", last_exc or error_msg.splitlines()[0], hint)

    return (
        "app_not_listening",
        last_exc or error_msg.splitlines()[0],
        "The container stayed running but did not respond on /health or / on port 8000. Verify the FastAPI entrypoint and port.",
    )
