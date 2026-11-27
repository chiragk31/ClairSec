"""
Tests for Issue 11: Project cascade delete, running-scan 409 refusal,
path containment, idempotent 404 on second delete, and source_path preservation.
"""
from __future__ import annotations

from pathlib import Path
import uuid

import pytest

from app.core.config import settings
from app.database.client import get_database
from app.database.models import ProjectRecord, ValidationStatus
from app.database.repositories import ProjectRepository


@pytest.fixture(autouse=True)
def _use_real_in_memory_db(app):
    prev = app.dependency_overrides.get(get_database)
    app.dependency_overrides[get_database] = get_database
    yield
    if prev is not None:
        app.dependency_overrides[get_database] = prev
    else:
        app.dependency_overrides.pop(get_database, None)


@pytest.mark.asyncio
async def test_delete_project_cascade_and_idempotent_404(authed_client, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_root", str(tmp_path / "ws"))
    src_dir = tmp_path / "user_source_app"
    src_dir.mkdir()
    (src_dir / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")

    create_resp = authed_client.post("/api/projects", json={"path": str(src_dir), "name": "to-delete"})
    assert create_resp.status_code == 201
    pid = create_resp.json()["id"]
    sid = str(uuid.uuid4())
    test_db = get_database()

    # Seed workspace, report files, and related DB documents
    ws_proj = Path(settings.workspace_root) / pid / "scan_workspace"
    ws_proj.mkdir(parents=True)
    (ws_proj / "main.py").write_text("copy", encoding="utf-8")

    rep_dir = Path(settings.workspace_root) / "reports" / sid
    rep_dir.mkdir(parents=True)
    (rep_dir / "report.json").write_text("{}", encoding="utf-8")

    await test_db["scans"].insert_one({"id": sid, "project_id": pid, "state": "completed"})
    await test_db["findings"].insert_one({"id": "f1", "project_id": pid, "scan_id": sid})
    await test_db["patches"].insert_one({"id": "p1", "project_id": pid, "scan_id": sid})
    await test_db["reports"].insert_one({"id": "r1", "scan_id": sid})
    await test_db["agent_events"].insert_one({"id": "e1", "scan_id": sid})

    # Delete project
    resp = authed_client.delete(f"/api/projects/{pid}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["deleted"] is True

    # Workspace & report dir removed; user's original source untouched
    assert not (Path(settings.workspace_root) / pid).exists()
    assert not rep_dir.exists()
    assert (src_dir / "main.py").is_file()

    # DB documents removed
    assert await test_db["projects"].find_one({"id": pid}) is None
    assert await test_db["scans"].find_one({"id": sid}) is None
    assert await test_db["findings"].find_one({"id": "f1"}) is None
    assert await test_db["patches"].find_one({"id": "p1"}) is None
    assert await test_db["reports"].find_one({"id": "r1"}) is None
    assert await test_db["agent_events"].find_one({"id": "e1"}) is None

    # Idempotent second delete -> 404
    resp2 = authed_client.delete(f"/api/projects/{pid}")
    assert resp2.status_code == 404


@pytest.mark.asyncio
async def test_delete_project_refuses_409_while_scan_running(authed_client, tmp_path: Path):
    src_dir = tmp_path / "running_app"
    src_dir.mkdir()
    (src_dir / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
    create_resp = authed_client.post("/api/projects", json={"path": str(src_dir), "name": "running-proj"})
    assert create_resp.status_code == 201
    pid = create_resp.json()["id"]
    sid = str(uuid.uuid4())
    test_db = get_database()
    await test_db["scans"].insert_one({"id": sid, "project_id": pid, "state": "running"})

    resp = authed_client.delete(f"/api/projects/{pid}")
    assert resp.status_code == 409

    # Force delete stops and deletes
    resp_force = authed_client.delete(f"/api/projects/{pid}?force=true")
    assert resp_force.status_code == 200
    assert await test_db["projects"].find_one({"id": pid}) is None


def test_delete_project_rejects_path_traversal_uuid(authed_client):
    resp = authed_client.delete("/api/projects/..%2F..%2Fetc")
    assert resp.status_code in (404, 422)
    resp2 = authed_client.delete("/api/projects/not-a-uuid")
    assert resp2.status_code == 422
