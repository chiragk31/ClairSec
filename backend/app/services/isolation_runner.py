"""
Reusable async isolation steps runner (A2, RULES §5a).

All blocking DockerManager and WorkspaceManager calls are executed off the event
loop in worker threads via anyio.to_thread.run_sync.
"""

from __future__ import annotations

import logging
import time
import traceback
from collections.abc import Awaitable, Callable
from typing import Any

import anyio

from app.core.logging import set_log_context
from app.core.validators import validate_project_id
from app.database.models import IsolationStatus, ProjectRecord
from app.database.repositories import ProjectRepository
from app.isolation.docker_manager import DockerManager
from app.isolation.errors import IsolationError
from app.isolation.sqlite_adapter import adapt_workspace_for_sqlite
from app.isolation.workspace import WorkspaceManager
from app.services.env_detector import (
    classify_isolation_failure,
    detect_env_vars_from_logs,
    sanitize_suggested_env_vars,
    scrub_isolation_text,
)

logger = logging.getLogger(__name__)


async def execute_isolation_steps(
    project_id: str,
    project_repo: ProjectRepository,
    docker_manager: DockerManager,
    workspace_manager: WorkspaceManager,
    *,
    is_cancelled_fn: Callable[[], Awaitable[bool]] | None = None,
    on_stage_fn: Callable[[str], Awaitable[None]] | None = None,
    scan_id: str | None = None,
    health_check_fn: Callable[[int], Awaitable[tuple[bool, dict[str, Any]]]] | None = None,
) -> ProjectRecord:
    """
    Execute full isolation lifecycle with async discipline:
      1. Workspace creation & SQLite adaptation (off event loop)
      2. Docker image build (off event loop)
      3. Container startup (off event loop)
      4. Proxy startup (off event loop)
      5. Health checking (off event loop)
      6. Error handling & teardown (off event loop)

    ``health_check_fn(proxy_port)`` optionally replaces the blocking health wait
    (JobService uses it for a cancellable async poll). It returns (healthy, diagnostics).

    This is the single isolation implementation: the manual Isolate job (JobService)
    and the Autopilot pipeline both run through it, so project env vars, failure
    classification and secret redaction behave identically on both paths.
    """
    validate_project_id(project_id)
    set_log_context(project_id=project_id, stage="isolation")
    start_time = time.monotonic()
    stage_durations: dict[str, float] = {}
    _stage_t0 = start_time
    _cur_stage: str | None = None
    logger.info(
        "Starting isolation steps for project %s",
        project_id[:8],
        extra={"event": "pipeline.stage.started", "stage": "isolation"},
    )

    record = await project_repo.get_by_id(project_id)
    if record is None:
        raise IsolationError(f"Project {project_id} not found")

    if record.validation_status.value != "valid":
        raise IsolationError(
            f"Project {project_id} cannot be isolated: validation_status="
            f"{record.validation_status}. Only valid projects can be isolated."
        )

    if not record.entry_point:
        raise IsolationError(
            f"Project {project_id} has no detected entry point. Cannot generate Dockerfile."
        )

    container_id: str | None = None
    workspace_path_str: str | None = None
    image_tag: str | None = None

    async def _transition(stage_name: str) -> None:
        nonlocal _stage_t0, _cur_stage
        now = time.monotonic()
        if _cur_stage is not None:
            stage_durations[_cur_stage] = round(now - _stage_t0, 3)
        _cur_stage = stage_name
        _stage_t0 = now
        set_log_context(stage=stage_name)
        if on_stage_fn:
            await on_stage_fn(stage_name)

    try:
        # ── Step 1: Create scan workspace ─────────────────────────────
        await _transition("workspace")
        record.isolation_status = IsolationStatus.BUILDING
        record = await project_repo.update(record)

        existing_workspace = await anyio.to_thread.run_sync(
            workspace_manager.get_project_root, project_id
        )
        if existing_workspace.exists():
            logger.info(
                "Existing workspace found for project %s — cleaning up before re-isolation.",
                project_id[:8],
                extra={"event": "workspace.cleanup.re_isolation"},
            )
            await anyio.to_thread.run_sync(
                workspace_manager.cleanup_workspace, project_id
            )

        workspace_path = await anyio.to_thread.run_sync(
            workspace_manager.create_scan_workspace, project_id, record.source_path
        )
        workspace_path_str = str(workspace_path)
        record.workspace_path = workspace_path_str
        record = await project_repo.update(record)

        # Adapt workspace for isolated SQLite storage if needed
        await _transition("sqlite_adapter")
        sqlite_result = await anyio.to_thread.run_sync(
            adapt_workspace_for_sqlite, workspace_path
        )
        if not sqlite_result.compatible:
            raise IsolationError(
                f"Incompatible SQLite configuration for project {project_id}: "
                f"{sqlite_result.incompatibility_reason}"
            )

        if is_cancelled_fn and await is_cancelled_fn():
            return record

        # ── Step 2: Build Docker image ────────────────────────────────
        await _transition("docker_build")
        image_tag = docker_manager.image_tag(project_id)
        await anyio.to_thread.run_sync(
            docker_manager.build_image,
            project_id,
            workspace_path,
            record.entry_point,
            record.dependency_file,
        )

        if is_cancelled_fn and await is_cancelled_fn():
            return record

        # ── Step 3: Start container ───────────────────────────────────
        await _transition("docker_container")
        container_env = dict(getattr(record, "env_vars", None) or {})
        container_env.update(sqlite_result.env_vars or {})
        container_id, container_name = await anyio.to_thread.run_sync(
            docker_manager.start_container,
            project_id,
            image_tag,
            None,
            container_env,
        )
        record.container_id = container_id
        record.container_name = container_name
        record = await project_repo.update(record)

        if is_cancelled_fn and await is_cancelled_fn():
            return record

        # ── Step 4: Start scanner proxy service (C3.3) ────────────────
        await _transition("docker_proxy")
        proxy_container_id, proxy_port = await anyio.to_thread.run_sync(
            docker_manager.start_proxy,
            project_id,
            container_name,
        )
        record.proxy_container_id = proxy_container_id
        record.proxy_port = proxy_port
        record = await project_repo.update(record)

        if is_cancelled_fn and await is_cancelled_fn():
            return record

        # ── Step 5: Health check via proxy ────────────────────────────
        await _transition("health_check")
        if health_check_fn is not None:
            healthy, diag = await health_check_fn(proxy_port)
        else:
            healthy = await anyio.to_thread.run_sync(
                docker_manager.wait_for_healthy,
                proxy_port,
                None,
                container_id,
            )
            diag = docker_manager.get_last_health_diagnostics() if not healthy else {}
        if not isinstance(diag, dict):
            diag = {}
        if not healthy:
            if is_cancelled_fn and await is_cancelled_fn():
                return record
            diag_parts = []
            if diag.get("probed_paths"):
                diag_parts.append(f"probed {', '.join(diag['probed_paths'])}")
            if diag.get("last_status_code") is not None:
                diag_parts.append(f"HTTP {diag['last_status_code']}")
            if diag.get("last_error"):
                diag_parts.append(f"error: {diag['last_error']}")
            diag_summary = f" ({'; '.join(diag_parts)})" if diag_parts else ""

            raise IsolationError(
                f"Container {container_name} failed health check via proxy within "
                f"the startup timeout{diag_summary}."
            )

        # ── Step 6: Mark ready ────────────────────────────────────────
        await _transition("ready")
        record.isolation_status = IsolationStatus.READY
        record.isolation_error = None
        record = await project_repo.update(record)

        elapsed = time.monotonic() - start_time
        logger.info(
            "Project %s isolation complete in %.2fs (stages=%s). Container: %s, Proxy port: %s",
            project_id[:8],
            elapsed,
            stage_durations,
            container_name,
            proxy_port,
            extra={
                "event": "pipeline.stage.succeeded",
                "stage": "isolation",
                "elapsed_sec": round(elapsed, 3),
                "stage_durations": stage_durations,
                "container_name": container_name,
                "proxy_port": proxy_port,
            },
        )
        return record

    except (IsolationError, Exception) as exc:
        elapsed = time.monotonic() - start_time
        proj_env = dict(getattr(record, "env_vars", None) or {})

        def _scrub(text: str | None) -> str:
            return scrub_isolation_text(text, proj_env)

        # Everything below the exception line is redacted BEFORE it is logged, persisted
        # or returned: configured env values (any key name) plus the C5.2 scrubbers.
        error_msg = _scrub(str(exc))
        tb_text = _scrub("".join(traceback.format_exception(exc)))
        logger.error(
            "Isolation failed for project %s after %.2fs: %s\n%s",
            project_id[:8],
            elapsed,
            error_msg,
            tb_text,
            extra={
                "event": "pipeline.stage.failed",
                "stage": "isolation",
                "elapsed_sec": round(elapsed, 3),
                "error": error_msg,
            },
        )

        target_logs: str | None = None
        proxy_logs: str | None = None
        if container_id:
            try:
                target_logs = _scrub(
                    await anyio.to_thread.run_sync(docker_manager.get_logs, container_id)
                )
                if target_logs and target_logs.strip():
                    logger.info(
                        "Captured target container logs before cleanup for %s:\n%s",
                        container_id[:12],
                        target_logs[-2000:],
                        extra={
                            "event": "docker.target.logs",
                            "container_id": container_id[:12],
                        },
                    )
            except Exception as log_err:
                logger.warning(
                    "Could not retrieve target logs before cleanup: %s",
                    _scrub(str(log_err)),
                )
        if record and record.proxy_container_id:
            try:
                proxy_logs = _scrub(
                    await anyio.to_thread.run_sync(
                        docker_manager.get_logs, record.proxy_container_id
                    )
                )
                if proxy_logs and proxy_logs.strip():
                    logger.info(
                        "Captured proxy container logs before cleanup for %s:\n%s",
                        record.proxy_container_id[:12],
                        proxy_logs[-2000:],
                        extra={
                            "event": "docker.proxy.logs",
                            "container_id": record.proxy_container_id[:12],
                        },
                    )
            except Exception as log_err:
                logger.warning(
                    "Could not retrieve proxy logs before cleanup: %s",
                    _scrub(str(log_err)),
                )

        full_error_msg = error_msg
        if (
            target_logs
            and target_logs.strip()
            and not target_logs.startswith("Container ")
        ):
            tail = "\n".join(target_logs.strip().splitlines()[-30:])
            full_error_msg = f"{error_msg}\n\nTarget container logs:\n{tail}"
        elif proxy_logs and "bad gateway" in error_msg.lower():
            tail = "\n".join(proxy_logs.strip().splitlines()[-30:])
            full_error_msg = f"{error_msg}\n\nProxy container logs:\n{tail}"

        full_error_msg = _scrub(full_error_msg)
        diag = (
            docker_manager.get_last_health_diagnostics()
            if hasattr(docker_manager, "get_last_health_diagnostics")
            else {}
        )
        if not isinstance(diag, dict):
            diag = {}
        failure_class, last_exc_line, fix_hint = classify_isolation_failure(
            error_msg,
            target_logs,
            container_exited=bool(diag.get("container_exited")),
        )
        last_exc_line = _scrub(last_exc_line)
        fix_hint = _scrub(fix_hint)
        detected_suggestions = sanitize_suggested_env_vars(
            detect_env_vars_from_logs(target_logs), proj_env
        )
        if detected_suggestions and record is not None:
            existing_names = {
                s.get("name")
                for s in (getattr(record, "suggested_env_vars", None) or [])
            }
            merged = list(getattr(record, "suggested_env_vars", None) or [])
            for item in detected_suggestions:
                if item["name"] not in existing_names:
                    merged.append(item)
            record.suggested_env_vars = merged

        # Best-effort cleanup off the event loop
        set_log_context(stage="cleanup")
        try:
            await anyio.to_thread.run_sync(
                docker_manager.cleanup_all, project_id, container_id
            )
        except Exception as cleanup_exc:
            logger.error(
                "Cleanup also failed for project %s: %s",
                project_id[:8],
                cleanup_exc,
                exc_info=True,
                extra={"event": "docker.cleanup.failed"},
            )
        try:
            await anyio.to_thread.run_sync(
                workspace_manager.cleanup_workspace, project_id
            )
        except Exception as cleanup_exc:
            logger.error(
                "Workspace cleanup failed for project %s: %s",
                project_id[:8],
                cleanup_exc,
                exc_info=True,
                extra={"event": "workspace.cleanup.failed"},
            )

        if record:
            record.isolation_status = IsolationStatus.IMPORT_FAILED
            record.isolation_error = full_error_msg[:2000]
            record.isolation_failure_class = failure_class
            record.isolation_fix_hint = _scrub(
                f"{fix_hint} (Last error: {last_exc_line})"
                if last_exc_line
                else fix_hint
            )
            record.container_id = None
            record.container_name = None
            record.proxy_container_id = None
            record.proxy_port = None
            record = await project_repo.update(record)
            return record
        raise
