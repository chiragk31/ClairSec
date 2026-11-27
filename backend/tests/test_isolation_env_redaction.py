"""
Env-var plumbing and secret redaction on the manual Isolate (JobService/HTTP) path.

Covers audit defects 1 and 2: project env vars must reach start_container, crash-on-startup
must be classified with a suggested env var, and no configured value (even under a key
name like DATABASE_URL) may appear in logs, API responses or persisted strings.
"""
from __future__ import annotations

import logging
import time
import uuid
from unittest.mock import MagicMock, patch

import pytest

from app.database.models import (
    IsolationStatus,
    JobRecord,
    ProjectRecord,
    ValidationStatus,
)
from app.services.env_detector import (
    detect_env_vars_from_logs,
    mask_env_vars,
    redact_project_env_values,
    sanitize_suggested_env_vars,
)

CANARY_PASSWORD = "canarypass"
DATABASE_URL = f"postgres://u:{CANARY_PASSWORD}@h/db"
STRIPE_X = "sk_live_CANARYstripe12345"
CANARIES = (CANARY_PASSWORD, DATABASE_URL, STRIPE_X, "CANARYstripe12345")

CRASH_LOGS = (
    "Traceback (most recent call last):\n"
    f'  File "main.py", line 3\nValueError: cannot connect to {DATABASE_URL}\n'
    f"stripe rejected key {STRIPE_X}\n"
    "HTTPException 403: This lab requires NYANIFY_LAB=true\n"
    f"HTTPException 500: requires DATABASE_URL={DATABASE_URL}\n"
    "KeyError: 'APP_SECRET'\n"
    "Application startup failed. Exiting.\n"
)


def _assert_clean(text: str) -> None:
    for c in CANARIES:
        assert c not in text, f"canary {c!r} leaked"


# ---------------------------------------------------------------------------
# Unit level
# ---------------------------------------------------------------------------

def test_value_based_redaction_ignores_key_name():
    env = {"DATABASE_URL": DATABASE_URL, "STRIPE_X": STRIPE_X, "MODE": "true"}
    out = redact_project_env_values(
        f"boom {DATABASE_URL} and {STRIPE_X} pw={CANARY_PASSWORD} mode=true", env
    )
    _assert_clean(out)
    assert "mode=true" in out  # harmless literals are not scrubbed


def test_value_based_redaction_covers_non_secret_looking_keys():
    out = redact_project_env_values("conn=opaque-value-123", {"WIDGET_NAME": "opaque-value-123"})
    assert "opaque-value-123" not in out


def test_mask_env_vars_masks_by_default():
    raw = {
        "DATABASE_URL": DATABASE_URL,
        "STRIPE_X": STRIPE_X,
        "CUSTOM": "hello-world",
        "NYANIFY_LAB": "true",
        "PORT": "8000",
    }
    masked = mask_env_vars(raw)
    assert masked["NYANIFY_LAB"] == "true"
    assert masked["PORT"] == "8000"
    for k in ("DATABASE_URL", "STRIPE_X", "CUSTOM"):
        assert masked[k] != raw[k]


def test_suggested_values_for_secret_looking_keys_are_hidden():
    found = {d["name"]: d for d in detect_env_vars_from_logs(CRASH_LOGS)}
    assert found["NYANIFY_LAB"]["suggested_value"] == "true"
    assert found["DATABASE_URL"]["suggested_value"] == ""
    _assert_clean(str(found))
    cleaned = sanitize_suggested_env_vars(
        [
            {"name": "STRIPE_X", "suggested_value": STRIPE_X},
            {"name": "ODD", "suggested_value": DATABASE_URL},
        ],
        {"STRIPE_X": STRIPE_X},
    )
    _assert_clean(str(cleaned))


# ---------------------------------------------------------------------------
# HTTP / JobService path
# ---------------------------------------------------------------------------

@pytest.fixture()
def stores(monkeypatch, tmp_path):
    from app.database.repositories import JobRepository, ProjectRepository
    from app.isolation.docker_manager import DockerManager
    from app.isolation.workspace import WorkspaceManager

    projects: dict[str, ProjectRecord] = {}
    jobs: dict[str, JobRecord] = {}

    async def p_get(self, pid):
        return projects.get(pid)

    async def p_update(self, rec):
        projects[rec.id] = rec
        return rec

    async def j_put(self, rec):
        jobs[rec.id] = rec
        return rec

    async def j_get(self, jid):
        return jobs.get(jid)

    monkeypatch.setattr(ProjectRepository, "get_by_id", p_get)
    monkeypatch.setattr(ProjectRepository, "update", p_update)
    monkeypatch.setattr(JobRepository, "create", j_put)
    monkeypatch.setattr(JobRepository, "get_by_id", j_get)
    monkeypatch.setattr(JobRepository, "update", j_put)

    ws = tmp_path / "ws"
    ws.mkdir()
    docker = MagicMock()
    docker.image_tag.return_value = "clairsec-img:latest"
    docker.start_container.return_value = ("target_cid", "target_name")
    docker.start_proxy.return_value = ("proxy_cid", 54321)
    docker.get_logs.side_effect = (
        lambda cid: CRASH_LOGS if cid == "target_cid" else "502 Bad Gateway"
    )
    docker.get_last_health_diagnostics.return_value = {"container_exited": True}
    # test_isolation.py reloads app.isolation.docker_manager, so services may hold an older
    # DockerManager class object than a fresh import: patch every class in circulation.
    import sys

    classes = {DockerManager}
    for mod in ("app.services.isolation_service", "app.services.job_service", "app.services.isolation_runner"):
        cls = getattr(sys.modules.get(mod), "DockerManager", None)
        if cls is not None:
            classes.add(cls)
    for cls in classes:
        monkeypatch.setattr(cls, "__init__", lambda self, *a, **k: None)
        for name in (
            "image_tag",
            "build_image",
            "start_container",
            "start_proxy",
            "get_logs",
            "cleanup_all",
            "get_last_health_diagnostics",
        ):
            monkeypatch.setattr(cls, name, getattr(docker, name))
    monkeypatch.setattr(WorkspaceManager, "create_scan_workspace", lambda self, pid, src: ws)
    monkeypatch.setattr(WorkspaceManager, "get_project_root", lambda self, pid: tmp_path / "nope")
    monkeypatch.setattr(WorkspaceManager, "cleanup_workspace", lambda self, pid: None)

    pid = str(uuid.uuid4())
    projects[pid] = ProjectRecord(
        id=pid,
        name="canary",
        source_path=str(tmp_path),
        validation_status=ValidationStatus.VALID,
        entry_point="main.py",
        dependency_file="requirements.txt",
        env_vars={"DATABASE_URL": DATABASE_URL, "STRIPE_X": STRIPE_X, "NYANIFY_LAB": "true"},
    )
    return {"projects": projects, "jobs": jobs, "docker": docker, "pid": pid}


def _wait_for_failure(client, pid):
    for _ in range(100):
        r = client.get(f"/api/projects/{pid}/status")
        if r.json()["isolation_status"] in ("import_failed", "ready"):
            return r
        time.sleep(0.1)
    raise AssertionError("isolation job never finished")


def test_http_isolate_passes_env_vars_and_classifies_crash_without_leaking(
    authed_client, stores, caplog
):
    from app.services.job_service import JobService

    pid = stores["pid"]

    async def never_healthy(self, job_id, port, timeout_sec=None):
        return False, {
            "probed_paths": ["/health"],
            "last_status_code": 502,
            "last_error": "Bad Gateway",
        }

    caplog.set_level(logging.DEBUG)
    with patch.object(JobService, "_poll_health_with_cancel", never_healthy):
        resp = authed_client.post(f"/api/projects/{pid}/isolate")
        assert resp.status_code == 202, resp.text
        status = _wait_for_failure(authed_client, pid)

    # 1) the saved project env vars reached the container start call
    container_env = stores["docker"].start_container.call_args[0][3]
    assert container_env["DATABASE_URL"] == DATABASE_URL
    assert container_env["NYANIFY_LAB"] == "true"

    # 2) classification + suggested env var on the HTTP path
    body = status.json()
    assert body["isolation_failure_class"] == "app_crashed_on_startup"
    names = {s["name"] for s in body["suggested_env_vars"]}
    assert "APP_SECRET" in names
    assert "NYANIFY_LAB" in names

    # 3) the canary never appears in any surface
    _assert_clean(status.text)
    _assert_clean(authed_client.get(f"/api/projects/{pid}").text)
    _assert_clean(caplog.text)
    rec = stores["projects"][pid]
    _assert_clean(rec.isolation_error or "")
    _assert_clean(rec.isolation_fix_hint or "")
    _assert_clean(str(rec.suggested_env_vars))
    _assert_clean(str(stores["jobs"]))


def test_logs_endpoint_and_project_get_redact_configured_values(authed_client, stores):
    pid = stores["pid"]
    rec = stores["projects"][pid]
    rec.container_id = "target_cid"
    rec.isolation_status = IsolationStatus.READY
    rec.isolation_fix_hint = f"Last error: {DATABASE_URL}"
    rec.suggested_env_vars = [
        {"name": "STRIPE_X", "suggested_value": STRIPE_X, "source": "crash_log"}
    ]

    logs = authed_client.get(f"/api/projects/{pid}/logs")
    assert logs.status_code == 200
    _assert_clean(logs.text)
    assert "<redacted:" in logs.text

    for url in (f"/api/projects/{pid}", f"/api/projects/{pid}/status"):
        resp = authed_client.get(url)
        assert resp.status_code == 200
        _assert_clean(resp.text)
    env = authed_client.get(f"/api/projects/{pid}").json()["env_vars"]
    assert env["NYANIFY_LAB"] == "true"
    assert env["DATABASE_URL"] != DATABASE_URL
