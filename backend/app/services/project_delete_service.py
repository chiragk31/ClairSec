"""
Project cascade deletion service (Issue 11).

Deletes a project and everything related to it in strict order:
  1. Check running scans / pipelines / isolation jobs (409 unless force=True).
  2. Stop and remove target & proxy containers.
  3. Remove per-scan internal networks.
  4. Remove images clairsec-image-<id8>* (including patched).
  5. Delete WORKSPACE_ROOT/{project_id}/ (contained inside WORKSPACE_ROOT; refuse symlinks).
  6. Delete report files under WORKSPACE_ROOT/reports/<scan_id>/ (contained; refuse symlinks).
  7. Delete DB documents across jobs, pipelines, scans, scan_counters, agent_events,
     test_cases, findings, patches, verification_results, reports, replays,
     assistant_conversations. ONLY when steps 2-6 fully succeeded: otherwise the
     project record and its data are kept so nothing is orphaned.
  8. Delete the projects document last.

force=True cancels running work and waits (bounded by FORCE_STOP_TIMEOUT_S) for it to
stop before touching its workspace. A partial result is reported item by item.

Never touches project.source_path (user's original source folder).
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import shutil
from typing import Any

import anyio
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.core.config import settings
from app.core.validators import validate_project_id
from app.database.repositories import ProjectRepository
from app.services.task_registry import task_registry

logger = logging.getLogger(__name__)

# How long force=True waits for cancelled scans/pipelines/jobs to actually stop.
FORCE_STOP_TIMEOUT_S = 8.0


class ProjectRunningError(Exception):
    """Raised when attempting to delete a project with active scans/pipelines/jobs."""


def _safe_rmtree_contained(target: Path, allowed_root: Path) -> tuple[bool, str | None]:
    """
    Delete `target` only if it does not involve symlinks and resolves strictly
    inside `allowed_root`. Never follows symlinks.
    """
    if not target.exists() and not target.is_symlink():
        return True, None

    if target.is_symlink():
        return False, f"Refused symlink at {target}"

    resolved_root = allowed_root.expanduser().resolve()
    resolved_target = target.resolve()
    if resolved_target == resolved_root or not resolved_target.is_relative_to(resolved_root):
        return False, f"Path containment violation: {resolved_target} is outside {resolved_root}"

    shutil.rmtree(resolved_target)
    return True, None


async def _wait_for_work_to_stop(
    db: AsyncIOMotorDatabase, task_ids: list[str], job_ids: list[str]
) -> list[str]:
    """Wait up to FORCE_STOP_TIMEOUT_S for cancelled tasks/jobs. Returns what is still active."""
    if not task_ids and not job_ids:
        return []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + FORCE_STOP_TIMEOUT_S

    tasks = {}
    for tid in task_ids:
        t = task_registry.get_task(tid)
        if t is not None and not t.done():
            tasks[tid] = t
    if tasks:
        await asyncio.wait(list(tasks.values()), timeout=max(0.0, deadline - loop.time()))
    alive = [tid for tid, t in tasks.items() if not t.done()]

    # Jobs run inside JobService; the runner confirms a stop by moving the stage to
    # "cancelled" (or finishing). Poll until then, within the same deadline.
    pending = list(job_ids)
    while pending:
        remaining = []
        for jid in pending:
            doc = await db["jobs"].find_one({"id": jid})
            if doc and doc.get("stage") not in ("cancelled", "ready", "failed"):
                remaining.append(jid)
        pending = remaining
        if not pending or loop.time() >= deadline:
            break
        await asyncio.sleep(0.25)
    return alive + [f"job {j}" for j in pending]


async def delete_project_cascade(
    project_id: str,
    db: AsyncIOMotorDatabase,
    *,
    force: bool = False,
    docker_manager: Any = None,
) -> dict[str, Any]:
    """Execute full cascade delete for `project_id`. Returns per-step report."""
    validate_project_id(project_id)
    repo = ProjectRepository(db)
    project = await repo.get_by_id(project_id)
    if project is None:
        raise FileNotFoundError(f"Project '{project_id}' not found.")

    # 1. Check active scans, pipelines, jobs
    running_scans = await db["scans"].find({"project_id": project_id, "state": "running"}).to_list(length=100)
    running_pipes = await db["pipelines"].find({"project_id": project_id, "status": "running"}).to_list(length=100)
    running_jobs = await db["jobs"].find({"project_id": project_id, "status": {"$in": ["pending", "running"]}}).to_list(length=100)

    to_wait: list[str] = []
    job_ids: list[str] = []
    if running_scans or running_pipes or running_jobs:
        if not force:
            raise ProjectRunningError(
                f"Cannot delete project '{project.name}': "
                f"{len(running_scans)} scan(s), {len(running_pipes)} pipeline(s), "
                f"{len(running_jobs)} isolation job(s) are currently running."
            )
        # Cancel active work first
        for s_ in running_scans:
            sid = s_.get("id")
            if sid:
                to_wait.append(sid)
                task_registry.request_cancellation(sid)
                await db["scans"].update_one({"id": sid}, {"$set": {"state": "cancelled", "terminal_reason": "project_deleted"}})
        for p_ in running_pipes:
            pid = p_.get("id")
            if pid:
                to_wait.append(pid)
                task_registry.request_cancellation(pid)
                await db["pipelines"].update_one({"id": pid}, {"$set": {"status": "cancelled"}})
        for j_ in running_jobs:
            jid = j_.get("id")
            if jid:
                job_ids.append(jid)
                await db["jobs"].update_one({"id": jid}, {"$set": {"status": "cancelled", "cancel_requested": True}})

    # Collect scan_ids for this project before deleting scans
    scan_docs = await db["scans"].find({"project_id": project_id}, {"id": 1}).to_list(length=5000)
    scan_ids = [d["id"] for d in scan_docs if d.get("id")]

    steps: dict[str, Any] = {}
    errors: list[str] = []
    items: list[dict[str, Any]] = []
    id8 = project_id[:8]

    def _item(step: str, ok: bool, detail: str | None = None) -> None:
        items.append({"step": step, "ok": ok, "detail": detail})

    # 1b. force=True: wait (bounded) until cancelled work has really stopped. Deleting a
    # workspace under a live task would corrupt it, so a task that will not stop blocks
    # file and DB deletion and the project is kept.
    still_running = await _wait_for_work_to_stop(db, to_wait, job_ids)
    if to_wait or job_ids:
        if still_running:
            msg = (
                f"Could not stop running work within {FORCE_STOP_TIMEOUT_S:.0f}s: "
                + ", ".join(still_running)
            )
            errors.append(msg)
            _item("stop_running_work", False, msg)
        else:
            _item("stop_running_work", True, f"stopped {len(to_wait) + len(job_ids)} task(s)")

    # 2-4. Docker cleanup (containers, networks, images including patched)
    def _docker_cleanup() -> dict[str, Any]:
        res = {"containers_removed": 0, "networks_removed": 0, "images_removed": 0, "errors": []}
        try:
            mgr = docker_manager
            if mgr is None:
                from app.isolation.docker_manager import DockerManager
                mgr = DockerManager()
            client = mgr._client
            # Stop & remove containers matching target or proxy prefix for id8
            for c in client.containers.list(all=True):
                cname = getattr(c, "name", "") or ""
                labels = getattr(c, "labels", {}) or {}
                if (
                    labels.get("project-id") == project_id
                    or cname.startswith(f"clairsec-target-{id8}")
                    or cname.startswith(f"clairsec-proxy-{id8}")
                ):
                    try:
                        c.remove(force=True)
                        res["containers_removed"] += 1
                    except Exception as exc:
                        res["errors"].append(f"container {cname}: {exc}")

            # Remove internal networks
            for net in client.networks.list():
                nname = getattr(net, "name", "") or ""
                if nname.startswith(f"cs-net-{id8}"):
                    try:
                        net.remove()
                        res["networks_removed"] += 1
                    except Exception as exc:
                        res["errors"].append(f"network {nname}: {exc}")

            # Remove images clairsec-image-<id8>*
            for img in client.images.list():
                for tag in getattr(img, "tags", []) or []:
                    if tag.startswith(f"clairsec-image-{id8}"):
                        try:
                            client.images.remove(tag, force=True)
                            res["images_removed"] += 1
                        except Exception as exc:
                            res["errors"].append(f"image {tag}: {exc}")
        except Exception as exc:
            # Docker daemon may be stopped; the caller decides whether that is fatal.
            res["docker_unavailable"] = str(exc)
        return res

    docker_res = await anyio.to_thread.run_sync(_docker_cleanup)
    steps["docker"] = docker_res
    if docker_res.get("errors"):
        errors.extend(docker_res["errors"])
        for e in docker_res["errors"]:
            _item("docker." + e.split(" ", 1)[0], False, e)
    if docker_res.get("docker_unavailable"):
        status_val = str(getattr(getattr(project, "isolation_status", None), "value", "pending"))
        has_runtime_records = bool(
            getattr(project, "container_id", None)
            or getattr(project, "proxy_container_id", None)
            or getattr(project, "container_name", None)
            or status_val != "pending"
        )
        if has_runtime_records:
            msg = (
                "Docker is unavailable, so this project's containers/networks/images "
                f"could not be removed and may be orphaned: {docker_res['docker_unavailable']}"
            )
            errors.append(msg)
            _item("docker.unavailable", False, msg)
        else:
            _item("docker.unavailable", True, "Docker not reachable; project has no container records")
    elif not docker_res.get("errors"):
        _item(
            "docker",
            True,
            f"{docker_res['containers_removed']} container(s), "
            f"{docker_res['networks_removed']} network(s), "
            f"{docker_res['images_removed']} image(s) removed",
        )

    # 5. Workspace deletion (contained in WORKSPACE_ROOT)
    ws_root = Path(settings.workspace_root or "~/.clairsec/workspaces").expanduser().resolve()
    proj_ws = ws_root / project_id
    if still_running:
        steps["workspace"] = {"deleted": False, "path": str(proj_ws), "error": "work still running; workspace kept"}
        _item("workspace", False, "work still running; workspace kept")
    else:
        try:
            ok, err = await anyio.to_thread.run_sync(_safe_rmtree_contained, proj_ws, ws_root)
            steps["workspace"] = {"deleted": ok, "path": str(proj_ws), "error": err}
            if not ok and err:
                errors.append(err)
            _item("workspace", ok, err)
        except Exception as exc:
            steps["workspace"] = {"deleted": False, "path": str(proj_ws), "error": str(exc)}
            errors.append(f"workspace: {exc}")
            _item("workspace", False, str(exc))

    # 6. Report files deletion (contained in WORKSPACE_ROOT/reports)
    reports_root = (ws_root / "reports").resolve()
    deleted_report_dirs = 0
    report_errors: list[str] = []
    for sid in scan_ids:
        if still_running:
            break
        rdir = reports_root / sid
        try:
            ok, err = await anyio.to_thread.run_sync(_safe_rmtree_contained, rdir, reports_root)
            if ok and rdir.parent == reports_root:
                deleted_report_dirs += 1
            elif not ok and err:
                errors.append(err)
                report_errors.append(err)
        except Exception as exc:
            errors.append(f"report dir {sid}: {exc}")
            report_errors.append(f"report dir {sid}: {exc}")
    steps["report_files"] = {"scan_dirs_cleaned": deleted_report_dirs}
    _item("report_files", not report_errors and not still_running, "; ".join(report_errors) or None)

    # 7. DB deletes happen ONLY after docker + file steps succeeded. Otherwise keep the
    # project record and every scan/finding so nothing is left dangling.
    if errors:
        steps["database"] = {"skipped": True, "reason": "earlier cleanup steps failed; data kept"}
        _item("database", False, "skipped: earlier cleanup steps failed; project data kept")
        _item("project", False, "kept: cleanup incomplete; retry the delete once the errors are fixed")
        return {
            "deleted": False,
            "partial": True,
            "project_id": project_id,
            "steps": steps,
            "items": items,
            "errors": errors,
        }

    # 7. Delete database documents across all related collections
    db_counts: dict[str, int] = {}
    by_project = [
        "jobs",
        "pipelines",
        "scans",
        "findings",
        "patches",
        "assistant_conversations",
    ]
    for col in by_project:
        try:
            res = await db[col].delete_many({"project_id": project_id})
            db_counts[col] = int(getattr(res, "deleted_count", 0))
        except Exception as exc:
            errors.append(f"db.{col}: {exc}")

    by_scan = [
        "scan_counters",
        "agent_events",
        "test_cases",
        "verification_results",
        "reports",
        "replays",
    ]
    for col in by_scan:
        try:
            filt: dict[str, Any] = (
                {"$or": [{"project_id": project_id}, {"scan_id": {"$in": scan_ids}}]}
                if scan_ids
                else {"project_id": project_id}
            )
            res = await db[col].delete_many(filt)
            db_counts[col] = int(getattr(res, "deleted_count", 0))
        except Exception as exc:
            errors.append(f"db.{col}: {exc}")

    # Also clean up findings/patches/scans by scan_id if any lacked project_id
    if scan_ids:
        for col in ("findings", "patches"):
            try:
                res = await db[col].delete_many({"scan_id": {"$in": scan_ids}})
                db_counts[col] = db_counts.get(col, 0) + int(getattr(res, "deleted_count", 0))
            except Exception as exc:
                errors.append(f"db.{col}(scan_id): {exc}")

    steps["database"] = db_counts

    # 8. Delete the projects document LAST only if no errors occurred
    if errors:
        _item("database", False, "; ".join(e for e in errors if e.startswith("db.")))
        _item("project", False, "kept: database cleanup incomplete")
        return {
            "deleted": False,
            "partial": True,
            "project_id": project_id,
            "steps": steps,
            "items": items,
            "errors": errors,
        }
    _item("database", True, None)

    del_res = await db["projects"].delete_one({"id": project_id})
    steps["project"] = {"deleted": int(getattr(del_res, "deleted_count", 0)) == 1}
    _item("project", True, None)
    return {
        "deleted": True,
        "partial": False,
        "project_id": project_id,
        "steps": steps,
        "items": items,
        "errors": [],
    }
