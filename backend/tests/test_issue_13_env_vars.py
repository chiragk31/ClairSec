"""
Tests for Issue 13: Project environment variables, auto-detection from logs/AST,
secret masking, early exit detection, and truthful failure classification.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.services.env_detector import (
    classify_isolation_failure,
    detect_env_vars_from_logs,
    detect_env_vars_from_source,
    is_secret_env_key,
    mask_env_vars,
    validate_env_vars,
)


def test_validate_and_mask_env_vars():
    """Keys must match [A-Z_][A-Z0-9_]*, max 32 entries, and secret-looking keys are masked."""
    valid = validate_env_vars({"NYANIFY_LAB": "true", "API_KEY": "super-secret-123", "DB_PASSWORD": "pw"})
    assert valid["NYANIFY_LAB"] == "true"

    assert is_secret_env_key("API_KEY") is True
    assert is_secret_env_key("DB_PASSWORD") is True
    assert is_secret_env_key("NYANIFY_LAB") is False

    masked = mask_env_vars(valid)
    assert masked["NYANIFY_LAB"] == "true"
    assert masked["API_KEY"] != "super-secret-123"
    assert masked["DB_PASSWORD"] != "pw"

    with pytest.raises(ValueError):
        validate_env_vars({"bad-key": "1"})

    with pytest.raises(ValueError):
        validate_env_vars({f"VAR_{i}": "x" for i in range(33)})


def test_detect_env_vars_from_crash_logs_nyanify_lab():
    """Detects 'requires NYANIFY_LAB=true' and 'KeyError: FOO_BAR' from container logs."""
    logs = (
        "INFO:     Started server process [1]\n"
        "INFO:     Waiting for application startup.\n"
        "HTTPException 403: This intentionally vulnerable lab requires NYANIFY_LAB=true\n"
        "ERROR:    Application startup failed. Exiting.\n"
    )
    detected = detect_env_vars_from_logs(logs)
    names = {d["name"]: d for d in detected}
    assert "NYANIFY_LAB" in names
    assert names["NYANIFY_LAB"]["suggested_value"] == "true"

    logs_keyerr = "Traceback...\nKeyError: 'APP_SECRET'\n"
    detected2 = detect_env_vars_from_logs(logs_keyerr)
    assert any(d["name"] == "APP_SECRET" for d in detected2)


def test_detect_env_vars_from_source_ast_and_env_example(tmp_path: Path):
    """Detects os.environ['X'], os.getenv('Y'), BaseSettings fields, and .env.example entries."""
    (tmp_path / ".env.example").write_text("SAMPLE_MODE=demo\n", encoding="utf-8")
    (tmp_path / "main.py").write_text(
        "import os\n"
        "from fastapi import FastAPI, HTTPException\n"
        "app = FastAPI()\n"
        "@app.on_event('startup')\n"
        "def startup():\n"
        "    if os.environ.get('NYANIFY_LAB') != 'true':\n"
        "        raise HTTPException(403, 'requires NYANIFY_LAB=true')\n"
        "    val = os.environ['REQUIRED_TOKEN']\n",
        encoding="utf-8",
    )
    detected = detect_env_vars_from_source(tmp_path)
    by_name = {d["name"]: d for d in detected}
    assert "NYANIFY_LAB" in by_name
    assert "REQUIRED_TOKEN" in by_name
    assert "SAMPLE_MODE" in by_name
    assert by_name["SAMPLE_MODE"]["suggested_value"] == "demo"


def test_classify_isolation_failure_categories():
    """Classifies build_failed, app_crashed_on_startup, network_or_proxy_error, app_not_listening."""
    cls1, line1, hint1 = classify_isolation_failure(
        "Container failed health check via proxy",
        "HTTPException 403: This intentionally vulnerable lab requires NYANIFY_LAB=true\nApplication startup failed. Exiting.",
        container_exited=True,
    )
    assert cls1 == "app_crashed_on_startup"
    assert "NYANIFY_LAB=true" in line1
    assert "NYANIFY_LAB" in hint1

    cls2, _, _ = classify_isolation_failure("Docker image build failed: pip install error", None, container_exited=False)
    assert cls2 == "build_failed"

    cls3, _, _ = classify_isolation_failure("Failed to start scanner proxy", None, container_exited=False)
    assert cls3 == "network_or_proxy_error"

    cls4, _, _ = classify_isolation_failure("Container failed health check via proxy within timeout", "INFO: Uvicorn running on http://0.0.0.0:8080", container_exited=False)
    assert cls4 == "app_not_listening"


def test_nyanify_lab_fixture_startup_behavior(tmp_path: Path, monkeypatch):
    """Fixture app aborts on startup unless NYANIFY_LAB=true; passes when set."""
    from fastapi.testclient import TestClient

    app_code = (
        "import os\n"
        "from contextlib import asynccontextmanager\n"
        "from fastapi import FastAPI, HTTPException\n"
        "@asynccontextmanager\n"
        "async def lifespan(app):\n"
        "    if os.environ.get('NYANIFY_LAB') != 'true':\n"
        "        raise HTTPException(status_code=403, detail='This intentionally vulnerable lab requires NYANIFY_LAB=true')\n"
        "    yield\n"
        "app = FastAPI(lifespan=lifespan)\n"
        "@app.get('/health')\n"
        "def health(): return {'status': 'ok'}\n"
    )
    ns: dict = {}
    exec(app_code, ns)
    app = ns["app"]

    monkeypatch.delenv("NYANIFY_LAB", raising=False)
    with pytest.raises(Exception) as exc_info:
        with TestClient(app):
            pass
    assert "NYANIFY_LAB=true" in str(exc_info.value)

    monkeypatch.setenv("NYANIFY_LAB", "true")
    with TestClient(app) as client:
        r = client.get("/health")
        assert r.status_code == 200
