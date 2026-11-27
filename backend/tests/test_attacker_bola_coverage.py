"""Audit defect 3: BOLA must test every object-id route, and record honest skips."""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from app.agents.attacker.attacker import AttackerAgent
from app.agents.builder.schemas import AgentContext, RouteItem, TestPrincipal
from app.targets.handle import LocalFixtureTargetHandle

VULN_FIXTURE = Path(__file__).parent / "fixtures" / "vulnerable_fastapi_app"


def _route(template: str, method: str = "GET") -> RouteItem:
    return RouteItem(
        route_template=template,
        method=method,
        handler_name="h",
        source_file="m.py",
        source_line_range=(1, 2),
        requires_auth=True,
    )


@pytest.mark.asyncio
async def test_bola_tests_every_object_id_route_and_records_skips():
    scan_id = str(uuid.uuid4())
    handle = LocalFixtureTargetHandle(fixture_dir=VULN_FIXTURE)
    await handle.start()
    try:
        context = AgentContext(
            project_id="p",
            scan_id=scan_id,
            routes=[
                _route("/profiles/{profile_id}"),
                _route("/files/{file_id}"),
                _route("/invoices/{inv_id}"),
                _route("/export/{format}"),
                _route("/users/{user_id}"),
                _route("/static/{filename}"),
            ],
            principals=[
                TestPrincipal(user_id="usr_alice_01", username="alice", token="Bearer alice-token-123", role="member"),
            ],
            auth_schemes=[],
        )
        result = await AttackerAgent().run_scan(context=context, target_handle=handle)
        bola = [tc for tc in result.test_cases if tc.category == "BOLA"]
        executed = {tc.route_template for tc in bola if tc.status == "executed"}
        skipped = {tc.route_template: tc for tc in bola if tc.status != "executed"}

        for t in ("/profiles/{profile_id}", "/files/{file_id}", "/invoices/{inv_id}"):
            assert t in executed, f"{t} was silently not tested"

        # Deliberate exclusions are recorded with a reason, never silently dropped.
        for t in ("/export/{format}", "/users/{user_id}", "/static/{filename}"):
            assert t not in executed
            assert t in skipped, f"{t} skipped without a record"
            assert skipped[t].skip_reason
        assert result.counters["tests_skipped_policy"] >= 3
        assert result.counters["tests_generated"] == len(result.test_cases)
    finally:
        await handle.stop()
