"""
Job supervisor and async execution service (OPERATIONS §5, RULES §5a).

Rules enforced:
  - No blocking I/O in coroutines: wrapped in anyio.to_thread.run_sync.
  - POST /isolate returns 202 with a job_id immediately; runs in background.
  - Cancellation token checked at phase boundaries and between poll cycles.
  - Reconciles orphaned containers and workspaces on backend startup.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from motor.motor_asyncio import AsyncIOMotorDatabase
import anyio

from app.core.config import settings
from app.core.logging import set_log_context
from app.core.validators import validate_project_id
from app.database.models import IsolationStatus, JobRecord, JobStatus, ProjectRecord
from app.database.repositories import JobRepository, ProjectRepository
from app.isolation.docker_manager import DockerManager
from app.isolation.errors import IsolationError
from app.isolation.workspace import WorkspaceManager
from app.services.isolation_runner import execute_isolation_steps

logger = logging.getLogger(__name__)


class JobService:
    def __init__(
        self,
        db: AsyncIOMotorDatabase,
        docker_manager: DockerManager | None = None,
        workspace_manager: WorkspaceManager | None = None,
    ) -> None:
        self._db = db
        self._job_repo = JobRepository(db)
        self._project_repo = ProjectRepository(db)
        self._workspace = workspace_manager or WorkspaceManager()
        self._docker_instance = docker_manager
        self._active_tasks: dict[str, asyncio.Task] = {}

    @property
    def _docker(self) -> DockerManager:
        if self._docker_instance is None:
            self._docker_instance = DockerManager()
        return self._docker_instance

    async def get_job(self, job_id: str) -> JobRecord | None:
        return await self._job_repo.get_by_id(job_id)

    async def cancel_job(self, job_id: str) -> JobRecord | None:
        """
        Request cancellation for an in-flight or queued job.
        Sets cancel_requested=True in DB and in memory.
        """
        job = await self._job_repo.get_by_id(job_id)
        if job is None:
            return None

        if job.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED, JobStatus.INTERRUPTED):
            return job

        job.cancel_requested = True
        job = await self._job_repo.update(job)
        logger.info("Cancellation requested for job %s (project %s)", job_id, job.project_id[:8])
        return job

    async def submit_isolation_job(self, project_id: str) -> JobRecord:
        """
        Validate project and queue isolation as a background job.
        Returns the created JobRecord immediately (202 Accepted).
        """
        validate_project_id(project_id)
        record = await self._project_repo.get_by_id(project_id)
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

        # Create job record
        job = JobRecord(
            project_id=project_id,
            status=JobStatus.PENDING,
            stage="queued",
        )
        job = await self._job_repo.create(job)
        set_log_context(job_id=job.id, project_id=project_id, stage="queued")

        # Spawn background task
        task = asyncio.create_task(
            self._run_isolation_job(job.id, project_id)
        )
        self._active_tasks[job.id] = task

        logger.info(
            "Queued isolation job %s for project %s (initial_status=pending, stage=queued)",
            job.id,
            project_id[:8],
            extra={"event": "job.isolation.queued"},
        )
        return job

    # Runner stage -> externally visible job stage (stable API contract).
    _STAGE_MAP = {
        "workspace": "creating_workspace",
        "sqlite_adapter": "creating_workspace",
        "docker_build": "building_image",
        "docker_container": "starting_target",
        "docker_proxy": "starting_proxy",
        "health_check": "health_checking",
        "ready": "ready",
    }

    async def _set_job_stage(self, job_id: str, runner_stage: str) -> None:
        job = await self._job_repo.get_by_id(job_id)
        if not job:
            return
        new_stage = self._STAGE_MAP.get(runner_stage, runner_stage)
        old_stage = job.stage
        job.stage = new_stage
        if new_stage != "ready":
            job.status = JobStatus.RUNNING
        await self._job_repo.update(job)
        set_log_context(stage=new_stage)
        logger.info(
            "Job transition: %s -> %s (status=%s)",
            old_stage,
            new_stage,
            job.status.value,
            extra={"event": "job.transition"},
        )

    async def _run_isolation_job(self, job_id: str, project_id: str) -> None:
        """
        Execute the isolation lifecycle in the background.

        The lifecycle itself lives in ``execute_isolation_steps`` (shared with the
        Autopilot pipeline) so project env vars, failure classification and secret
        redaction are implemented exactly once. This method only maps stages onto
        the job record, supplies the cancel hooks and finalises the job status.
        """
        job = await self._job_repo.get_by_id(job_id)
        if not job:
            return
        if not await self._project_repo.get_by_id(project_id):
            return

        t_job_start = time.perf_counter()
        set_log_context(job_id=job_id, project_id=project_id, stage="starting")
        logger.info(
            "Starting background isolation job %s for project %s",
            job_id,
            project_id[:8],
            extra={"event": "job.isolation.started"},
        )

        try:
            job.status = JobStatus.RUNNING
            job.stage = "starting"
            await self._job_repo.update(job)

            if await self._is_cancelled(job_id):
                await self._handle_cancelled(job_id, project_id)
                return

            async def _on_stage(stage: str) -> None:
                await self._set_job_stage(job_id, stage)

            async def _is_cancelled_fn() -> bool:
                return await self._is_cancelled(job_id)

            async def _health(port: int) -> tuple[bool, dict[str, Any]]:
                return await self._poll_health_with_cancel(job_id, port)

            record = await execute_isolation_steps(
                project_id,
                self._project_repo,
                self._docker,
                self._workspace,
                is_cancelled_fn=_is_cancelled_fn,
                on_stage_fn=_on_stage,
                health_check_fn=_health,
            )

            if await self._is_cancelled(job_id):
                await self._handle_cancelled(
                    job_id,
                    project_id,
                    container_id=getattr(record, "container_id", None),
                    image_tag=self._docker.image_tag(project_id),
                )
                return

            elapsed = time.perf_counter() - t_job_start
            job = await self._job_repo.get_by_id(job_id)
            if job is None:
                return
            if record.isolation_status == IsolationStatus.READY:
                job.status = JobStatus.COMPLETED
                job.stage = "ready"
                await self._job_repo.update(job)
                logger.info(
                    "Isolation job %s succeeded in %.3fs for project %s",
                    job_id,
                    elapsed,
                    project_id[:8],
                    extra={"event": "job.isolation.succeeded"},
                )
            else:
                # The shared runner already redacted, classified, persisted and cleaned up.
                job.status = JobStatus.FAILED
                job.error = (record.isolation_error or "Isolation failed")[:1000]
                await self._job_repo.update(job)
                logger.warning(
                    "Isolation job %s failed after %.3fs (class=%s)",
                    job_id,
                    elapsed,
                    getattr(record, "isolation_failure_class", None),
                    extra={"event": "job.isolation.failed"},
                )

        except Exception as exc:  # noqa: BLE001 - runner failures are normally handled inside
            from app.services.env_detector import scrub_isolation_text

            rec = await self._project_repo.get_by_id(project_id)
            env = dict(getattr(rec, "env_vars", None) or {}) if rec else {}
            msg = scrub_isolation_text(str(exc), env)
            if await self._is_cancelled(job_id):
                await self._handle_cancelled(job_id, project_id)
            else:
                logger.error(
                    "Isolation job %s crashed: %s",
                    job_id,
                    msg,
                    extra={"event": "job.isolation.failed"},
                )
                job = await self._job_repo.get_by_id(job_id)
                if job:
                    job.status = JobStatus.FAILED
                    job.error = msg[:1000]
                    await self._job_repo.update(job)
                if rec:
                    rec.isolation_status = IsolationStatus.IMPORT_FAILED
                    rec.isolation_error = msg[:2000]
                    rec.container_id = None
                    rec.container_name = None
                    rec.proxy_container_id = None
                    rec.proxy_port = None
                    await self._project_repo.update(rec)
                for fn, args in (
                    (self._docker.cleanup_all, (project_id, None)),
                    (self._workspace.cleanup_workspace, (project_id,)),
                ):
                    try:
                        await anyio.to_thread.run_sync(fn, *args)
                    except Exception:  # noqa: BLE001
                        logger.warning("Cleanup after crashed job %s failed", job_id)
        finally:
            self._active_tasks.pop(job_id, None)

    async def _is_cancelled(self, job_id: str) -> bool:
        job = await self._job_repo.get_by_id(job_id)
        return bool(job and job.cancel_requested)

    async def _handle_cancelled(
        self,
        job_id: str,
        project_id: str,
        container_id: str | None = None,
        image_tag: str | None = None,
    ) -> None:
        """Teardown on cancellation: prune container, image, and workspace."""
        logger.info("Processing cancellation for job %s (project %s)", job_id, project_id[:8])
        job = await self._job_repo.get_by_id(job_id)
        if job:
            job.status = JobStatus.CANCELLED
            job.stage = "cancelled"
            await self._job_repo.update(job)

        record = await self._project_repo.get_by_id(project_id)
        if record:
            record.isolation_status = IsolationStatus.STOPPED
            record.container_id = None
            record.container_name = None
            record.proxy_container_id = None
            record.proxy_port = None
            await self._project_repo.update(record)

        try:
            await anyio.to_thread.run_sync(self._docker.cleanup_all, project_id, container_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Cleanup on cancel error: %s", exc)

        try:
            await anyio.to_thread.run_sync(self._workspace.cleanup_workspace, project_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Workspace cleanup on cancel error: %s", exc)

    async def _poll_health_with_cancel(
        self,
        job_id: str,
        proxy_port: int,
        timeout_sec: int | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Poll health endpoint asynchronously, checking for cancellation on each iteration."""
        import httpx

        timeout = timeout_sec or settings.docker_startup_timeout
        base_url = f"http://127.0.0.1:{proxy_port}"
        deadline = time.monotonic() + timeout

        diagnostics: dict[str, Any] = {
            "base_url": base_url,
            "probed_paths": ["/health", "/"],
            "last_status_code": None,
            "last_error": None,
            "attempts": 0,
        }

        async with httpx.AsyncClient(timeout=2.0) as client:
            while time.monotonic() < deadline:
                if await self._is_cancelled(job_id):
                    return False, diagnostics
                for path in ("/health", "/"):
                    try:
                        diagnostics["attempts"] += 1
                        resp = await client.get(f"{base_url}{path}")
                        diagnostics["last_status_code"] = resp.status_code
                        if resp.status_code < 400:
                            return True, diagnostics
                    except (httpx.HTTPError, OSError) as exc:
                        diagnostics["last_error"] = str(exc)
                await asyncio.sleep(1.0)
        return False, diagnostics

    async def reconcile_startup(self) -> int:
        """
        Reconcile in-flight jobs and containers from a previous backend run (OPERATIONS §5).
        Finds all jobs in 'pending' or 'running' state, marks them 'interrupted',
        and cleans up any orphaned workspaces or containers.
        """
        logger.info(
            "Starting startup reconciliation check for in-flight jobs and containers...",
            extra={"event": "job.reconcile.started"},
        )
        active_jobs = await self._job_repo.get_active_jobs()
        reconciled_count = 0
        for job in active_jobs:
            job.status = JobStatus.INTERRUPTED
            job.error = "Backend restarted while job was in-flight."
            await self._job_repo.update(job)

            project = await self._project_repo.get_by_id(job.project_id)
            if project:
                if project.isolation_status in (IsolationStatus.BUILDING, IsolationStatus.PENDING):
                    project.isolation_status = IsolationStatus.IMPORT_FAILED
                    project.isolation_error = "Isolation interrupted by backend restart."
                    project.container_id = None
                    project.container_name = None
                    project.proxy_container_id = None
                    project.proxy_port = None
                    await self._project_repo.update(project)

                try:
                    await anyio.to_thread.run_sync(
                        self._docker.cleanup_all, project.id, project.container_id
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Reconcile docker cleanup: %s", exc)

                try:
                    await anyio.to_thread.run_sync(
                        self._workspace.cleanup_workspace, project.id
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Reconcile workspace cleanup: %s", exc)

            reconciled_count += 1

        logger.info(
            "Startup reconciliation complete: processed %d interrupted job(s)",
            reconciled_count,
            extra={"event": "job.reconcile.completed"},
        )
        return reconciled_count
