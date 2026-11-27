"""
Audit defect 4: project cascade delete must not leave a project record whose data is gone.

- docker/file failures keep the project record and its scans/findings, reported item by item
- a stopped Docker daemon is a failure when the project has container/image records
- force=true waits (bounded) for cancelled work before deleting its workspace
- partial results are HTTP 207 structured JSON, never a 500
"""
from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.database.client import get_database
from app.database.models import IsolationStatus, ProjectRecord, ValidationStatus
from app.database.repositories import ProjectRepository
from app.services import project_delete_service as svc
from app.services.project_delete_service import delete_project_cascade
from app.services.task_registry import task_registry


@pytest.fixture(autouse=True)
def _real_db(app, authed_client):
    from app.database.client import get_database as gd

    prev = app.dependency_overrides.get(gd)
    app.dependency_overrides[gd] = gd
    yield
    if prev is not None:
        app.dependency_overrides[gd] = prev
    else:
        app.dependency_overrides.pop(gd, None)


async def _seed(tmp_path: Path, *, container: bool) -> tuple[str, str]:
    pid, sid = str(uuid.uuid4()), str(uuid.uuid4())
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    (src / "main.py").write_text("x", encoding="utf-8")
    rec = ProjectRecord(
        id=pid,
        name="p",
        source_path=str(src),
        validation_status=ValidationStatus.VALID,
        container_id="cid123" if container else None,
        isolation_status=IsolationStatus.READY if container else IsolationStatus.PENDING,
    )
    await ProjectRepository(get_database()).create(rec)
    db = get_database()
    await db["scans"].insert_one({"id": sid, "project_id": pid, "state": "completed"})
    await db["findings"].insert_one({"id": "f-" + pid, "project_id": pid, "scan_id": sid})
    return pid, sid


def _docker(containers=(), networks=(), images=()):
    client = SimpleNamespace(
        containers=SimpleNamespace(list=lambda all=True: list(containers)),
        networks=SimpleNamespace(list=lambda: list(networks)),
        images=SimpleNamespace(list=lambda: list(images), remove=lambda *a, **k: None),
    )
    return SimpleNamespace(_client=client)


class _DownDocker:
    @property
    def _client(self):
        raise RuntimeError("docker daemon is not running")


@pytest.mark.asyncio
async def test_container_removal_failure_keeps_project_and_data(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_root", str(tmp_path / "ws"))
    pid, sid = await _seed(tmp_path, container=True)

    def _boom(force=True):
        raise RuntimeError("cannot remove")

    c = SimpleNamespace(name=f"clairsec-target-{pid[:8]}", labels={}, remove=_boom)
    res = await delete_project_cascade(pid, get_database(), docker_manager=_docker([c]))

    assert res["deleted"] is False and res["partial"] is True
    db = get_database()
    assert await db["projects"].find_one({"id": pid}) is not None
    assert await db["scans"].find_one({"id": sid}) is not None
    assert await db["findings"].find_one({"project_id": pid}) is not None
    assert res["steps"]["database"].get("skipped") is True
    failed = [i for i in res["items"] if not i["ok"]]
    assert any(i["step"].startswith("docker") for i in failed)


@pytest.mark.asyncio
async def test_docker_unavailable_with_container_records_is_partial(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_root", str(tmp_path / "ws"))
    pid, sid = await _seed(tmp_path, container=True)
    res = await delete_project_cascade(pid, get_database(), docker_manager=_DownDocker())
    assert res["partial"] is True and res["deleted"] is False
    assert await get_database()["projects"].find_one({"id": pid}) is not None
    assert await get_database()["scans"].find_one({"id": sid}) is not None
    assert any("docker" in e.lower() for e in res["errors"])


@pytest.mark.asyncio
async def test_docker_unavailable_without_container_records_still_deletes(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_root", str(tmp_path / "ws"))
    pid, sid = await _seed(tmp_path, container=False)
    res = await delete_project_cascade(pid, get_database(), docker_manager=_DownDocker())
    assert res["deleted"] is True and res["partial"] is False
    assert await get_database()["projects"].find_one({"id": pid}) is None
    assert (tmp_path / "src" / "main.py").is_file()


@pytest.mark.asyncio
async def test_force_waits_for_cancelled_task_before_deleting_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_root", str(tmp_path / "ws"))
    pid, sid = await _seed(tmp_path, container=False)
    ws = Path(settings.workspace_root) / pid
    ws.mkdir(parents=True)
    (ws / "f.txt").write_text("x", encoding="utf-8")
    await get_database()["scans"].update_one({"id": sid}, {"$set": {"state": "running"}})

    seen: dict[str, bool] = {}

    async def worker():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.4)  # slow teardown that still needs the workspace
            seen["workspace_existed_at_teardown_end"] = ws.exists()
            raise

    task = asyncio.create_task(worker())
    task_registry.register(sid, task)
    await asyncio.sleep(0)  # let the worker start

    res = await delete_project_cascade(pid, get_database(), force=True, docker_manager=_docker())
    assert seen.get("workspace_existed_at_teardown_end") is True
    assert res["deleted"] is True
    assert not ws.exists()


@pytest.mark.asyncio
async def test_force_with_unstoppable_task_keeps_workspace_and_project(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_root", str(tmp_path / "ws"))
    monkeypatch.setattr(svc, "FORCE_STOP_TIMEOUT_S", 0.3)
    pid, sid = await _seed(tmp_path, container=False)
    ws = Path(settings.workspace_root) / pid
    ws.mkdir(parents=True)
    await get_database()["scans"].update_one({"id": sid}, {"$set": {"state": "running"}})

    stop = asyncio.Event()

    async def stubborn():
        while not stop.is_set():
            try:
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                continue  # ignores cancellation

    task = asyncio.create_task(stubborn())
    task_registry.register(sid, task)
    await asyncio.sleep(0)
    try:
        res = await delete_project_cascade(pid, get_database(), force=True, docker_manager=_docker())
    finally:
        stop.set()
        await task

    assert res["partial"] is True and res["deleted"] is False
    assert ws.exists()
    assert await get_database()["projects"].find_one({"id": pid}) is not None
    assert any(i["step"] == "stop_running_work" and not i["ok"] for i in res["items"])


@pytest.mark.asyncio
async def test_http_partial_delete_is_207_json_not_500(authed_client, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_root", str(tmp_path / "ws"))
    pid, sid = await _seed(tmp_path, container=True)

    class _Boom:
        def __init__(self, *a, **k):
            raise RuntimeError("daemon down")

    monkeypatch.setattr("app.isolation.docker_manager.DockerManager", _Boom)
    resp = authed_client.delete(f"/api/projects/{pid}")
    assert resp.status_code == 207, resp.text
    body = resp.json()
    assert body["partial"] is True and body["deleted"] is False
    assert isinstance(body["items"], list) and body["errors"]
    assert await get_database()["projects"].find_one({"id": pid}) is not None
