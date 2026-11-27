"""
Tests for Issue 4: Projects, scans, and reports are sorted by created_at descending
with a stable tie-break by id descending.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.database.client import get_database
from app.database.models import ProjectRecord, ScanRecord, ValidationStatus
from app.database.repositories import ProjectRepository, ScanRepository
from app.reporting.service import list_reports


@pytest.mark.asyncio
async def test_repositories_and_reports_sort_newest_first_with_id_tiebreak(authed_client):
    db = get_database()
    t0 = datetime(2026, 11, 27, 10, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=5)

    # Clear collections in case prior tests left records
    await db["projects"].delete_many({})
    await db["scans"].delete_many({})
    await db["reports"].delete_many({})

    proj_repo = ProjectRepository(db)
    await proj_repo.create(
        ProjectRecord(
            id="proj-a",
            name="oldest",
            source_path="/tmp/a",
            validation_status=ValidationStatus.VALID,
            created_at=t0,
            updated_at=t0,
        )
    )
    await proj_repo.create(
        ProjectRecord(
            id="proj-b",
            name="tie-b",
            source_path="/tmp/b",
            validation_status=ValidationStatus.VALID,
            created_at=t1,
            updated_at=t1,
        )
    )
    await proj_repo.create(
        ProjectRecord(
            id="proj-c",
            name="tie-c",
            source_path="/tmp/c",
            validation_status=ValidationStatus.VALID,
            created_at=t1,
            updated_at=t1,
        )
    )

    projects = await proj_repo.list_all()
    assert [p.id for p in projects] == ["proj-c", "proj-b", "proj-a"]

    scan_repo = ScanRepository(db)
    await scan_repo.create(ScanRecord(id="scan-1", project_id="proj-a", created_at=t0))
    await scan_repo.create(ScanRecord(id="scan-2", project_id="proj-a", created_at=t1))
    await scan_repo.create(ScanRecord(id="scan-3", project_id="proj-a", created_at=t1))

    scans_all = await scan_repo.list_all()
    assert [s.id for s in scans_all] == ["scan-3", "scan-2", "scan-1"]

    scans_proj = await scan_repo.list_by_project("proj-a")
    assert [s.id for s in scans_proj] == ["scan-3", "scan-2", "scan-1"]

    await db["reports"].insert_one({"id": "rep-1", "scan_id": "scan-1", "created_at": t0.isoformat()})
    await db["reports"].insert_one({"id": "rep-2", "scan_id": "scan-2", "created_at": t1.isoformat()})
    await db["reports"].insert_one({"id": "rep-3", "scan_id": "scan-3", "created_at": t1.isoformat()})

    reports = await list_reports(db)
    assert [r["id"] for r in reports] == ["rep-3", "rep-2", "rep-1"]
