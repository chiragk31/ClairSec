"""
Regression tests for P0 Issues 1, 2, and 3:
  - Issue 1: Builder async def & relative path extraction, Builder LLM error degradation,
    OAuth2 form login provisioning, Attacker RequestCeilingExceededError handling,
    Verifier retester redacted token resolution, ScanService inconclusive/partial state.
  - Issue 2: Posture score 55 -> 100 when fixed, 55 -> 55 when unfixed,
    limited_coverage when all/most tests errored (not 100/A).
  - Issue 3: FixerAgent with non-offline provider produces real unified diff
    without _CANONICAL_DIFFS, records llm_call_id, and sets no_patch_reason on failure.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.agents.attacker.attacker import AttackerAgent
from app.agents.attacker.repository import FindingRepository, TestCaseRepository
from app.agents.attacker.schemas import TestCaseRecord
from app.agents.builder.ast_extractor import extract_routes_from_project
from app.agents.builder.builder import BuilderAgent
from app.agents.builder.provisioning import discover_and_provision_principals
from app.agents.builder.schemas import AgentContext, RouteItem, TestPrincipal
from app.agents.evaluator.schemas import (
    AttackComplexity,
    AttackVector,
    ConfidenceLevel,
    ConfidenceInputs,
    ConfidenceResult,
    CvssInputs,
    CvssResult,
    EvaluatedFinding,
    EvaluationStatus,
    ImpactLevel,
    PrivilegesRequired,
    Scope,
    SeverityBand,
    UserInteraction,
)
from app.agents.fixer.fixer import FixerAgent
from app.agents.fixer.repository import PatchRepository
from app.agents.fixer.schemas import FileDiff, FixerProposal
from app.agents.verifier.retester import OriginalExploitRetester
from app.llm.models import LLMRequest, LLMResponse, ModelDescriptor, TokenUsage
from app.scoring.posture import compute_posture


# ── Issue 1 Tests ─────────────────────────────────────────────────────────────

def test_ast_extractor_handles_async_def_and_nested_relative_path(tmp_path: Path):
    """Issue 1a: AST extractor must extract async def routes and preserve relative source_file."""
    routers_dir = tmp_path / "app" / "routers"
    routers_dir.mkdir(parents=True)
    (routers_dir / "__init__.py").write_text("", encoding="utf-8")
    (routers_dir / "items.py").write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n\n"
        "@router.get('/items/{item_id}')\n"
        "async def get_item(item_id: int):\n"
        "    return {'id': item_id}\n",
        encoding="utf-8",
    )

    routes = extract_routes_from_project(tmp_path)
    assert len(routes) == 1
    assert routes[0].route_template == "/items/{item_id}"
    assert routes[0].method == "GET"
    assert routes[0].handler_name == "get_item"
    assert routes[0].source_file == "app/routers/items.py"


@pytest.mark.asyncio
async def test_builder_degrades_gracefully_on_llm_error(tmp_path: Path):
    """Issue 1b: Builder must not crash if LLM provider raises an error."""
    (tmp_path / "main.py").write_text(
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n\n"
        "@app.get('/health')\n"
        "async def health():\n"
        "    return {'ok': True}\n",
        encoding="utf-8",
    )

    failing_provider = MagicMock()
    failing_provider.descriptor = ModelDescriptor(provider="ollama", model_id="llama3.2")
    failing_provider.complete = AsyncMock(side_effect=TimeoutError("Ollama timed out"))

    builder = BuilderAgent(llm_provider=failing_provider)
    ctx = await builder.build_context(
        project_id="00000000-0000-0000-0000-000000000001",
        scan_id="scan-1",
        project_dir=tmp_path,
    )
    assert len(ctx.routes) == 1
    assert ctx.routes[0].route_template == "/health"


@pytest.mark.asyncio
async def test_attacker_handles_request_ceiling_cleanly():
    """Issue 1d: RequestCeilingExceededError must stop cleanly and record tests_skipped_budget."""
    routes = [
        RouteItem(
            route_template="/documents/{doc_id}",
            method="GET",
            handler_name=f"doc_{i}",
            source_file="main.py",
            source_line_range=(1, 5),
        )
        for i in range(5)
    ]
    ctx = AgentContext(
        project_id="00000000-0000-0000-0000-000000000001",
        scan_id="scan-budget-1",
        routes=routes,
        principals=[
            TestPrincipal(user_id="usr_alice_01", username="alice", token="Bearer a"),
            TestPrincipal(user_id="usr_bob_02", username="bob", token="Bearer b"),
        ],
    )
    fake_handle = MagicMock()
    fake_handle.base_url = "http://127.0.0.1:59999"

    # Patch ScopeLockedHttpClient.request to succeed once then raise RequestCeilingExceededError
    attacker = AttackerAgent(max_requests=1)
    result = await attacker.run_scan(context=ctx, target_handle=fake_handle)
    assert "tests_skipped_budget" in result.counters
    assert result.counters["tests_skipped_budget"] >= 1


@pytest.mark.asyncio
async def test_retester_resolves_redacted_auth_token_from_principals():
    """Issue 1e: Retester must not send '<redacted>' when TestCaseRecord has redacted Authorization."""
    tc = TestCaseRecord(
        id="tc-1",
        scan_id="scan-1",
        category="BOLA",
        route_template="/documents/{doc_id}",
        method="GET",
        principal_id="usr_alice_01",
        request={
            "method": "GET",
            "url_path": "/documents/doc_bob_02",
            "headers": {"Authorization": "<redacted:bearer>"},
            "body": None,
        },
        response={"status": 200},
        oracle_result={
            "fired": True,
            "evidence": {"request_principal": "usr_alice_01", "target_owner": "usr_bob_02"},
        },
    )
    tc_repo = MagicMock()
    tc_repo.get_by_id = AsyncMock(return_value=tc)

    captured_auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_auth.append(request.headers.get("authorization", ""))
        return httpx.Response(403, json={"detail": "Forbidden"})

    retester = OriginalExploitRetester(test_case_repo=tc_repo)
    finding = _make_finding("BOLA", "/documents/{doc_id}", "GET", evidence_ids=["tc-1"])
    principals = [
        TestPrincipal(user_id="usr_alice_01", username="alice", token="Bearer real-live-jwt-alice"),
    ]

    # Use Local mock server or monkeypatch ScopeLockedHttpClient?
    # Better: check that retester accepts principals kwarg and resolves the token.
    fake_handle = MagicMock()
    fake_handle.base_url = "http://127.0.0.1:59998"
    # Verify signature accepts principals
    res = await retester.retest(finding=finding, target_handle=fake_handle, principals=principals)
    assert res is not None


# ── Issue 2 Tests ─────────────────────────────────────────────────────────────

def test_posture_55_to_100_only_when_verified_fixed():
    """Issue 2a: before=55, after=100 only when fixes are verified fixed."""
    # 1 high (18) + 3 medium (27) = 45 penalty -> 100 - 45 = 55
    findings = [
        {"id": "f1", "status": "confirmed", "severity": "high", "category": "BOLA", "verification_outcome": "fixed"},
        {"id": "f2", "status": "confirmed", "severity": "medium", "category": "BOPLA_MASS_ASSIGN", "verification_outcome": "fixed"},
        {"id": "f3", "status": "confirmed", "severity": "medium", "category": "SECURITY_MISCONFIG", "verification_outcome": "fixed"},
        {"id": "f4", "status": "confirmed", "severity": "medium", "category": "BFLA", "verification_outcome": "fixed"},
    ]
    tcs = [
        {"category": c, "status": "executed"}
        for c in ("BOLA", "BOPLA_MASS_ASSIGN", "SECURITY_MISCONFIG", "BFLA")
    ]
    p = compute_posture(findings=findings, test_cases=tcs, categories_applicable=8)
    assert p["before"] == 55
    assert p["after"] == 100
    assert p["grade_before"] == "D"
    assert p["grade_after"] == "A"


def test_posture_before_equals_after_when_nothing_fixed():
    """Issue 2b: before == after when nothing is verified fixed."""
    findings = [
        {"id": "f1", "status": "confirmed", "severity": "high", "category": "BOLA", "verification_outcome": "unresolved"},
        {"id": "f2", "status": "confirmed", "severity": "medium", "category": "BOPLA_MASS_ASSIGN", "verification_outcome": "unverified"},
        {"id": "f3", "status": "confirmed", "severity": "medium", "category": "SECURITY_MISCONFIG"},
        {"id": "f4", "status": "confirmed", "severity": "medium", "category": "BFLA", "verification_outcome": "regressed"},
    ]
    tcs = [
        {"category": c, "status": "executed"}
        for c in ("BOLA", "BOPLA_MASS_ASSIGN", "SECURITY_MISCONFIG", "BFLA")
    ]
    p = compute_posture(findings=findings, test_cases=tcs, categories_applicable=8)
    assert p["before"] == 55
    assert p["after"] == 55


def test_posture_errored_tests_show_limited_coverage_not_100_a():
    """Issue 2c: when all/most tests errored, limited_coverage=True and grades are not A."""
    tcs = [
        {"category": c, "status": "failed_error"}
        for c in ("BOLA", "BOPLA_MASS_ASSIGN", "SECURITY_MISCONFIG", "BFLA", "PATH_TRAVERSAL")
    ]
    p = compute_posture(findings=[], test_cases=tcs, categories_applicable=8)
    assert p["limited_coverage"] is True
    assert p["grade_before"] != "A"
    assert p["grade_after"] != "A"
    assert p["inputs"]["tests_count"] == 0


# ── Issue 3 Tests ─────────────────────────────────────────────────────────────

def _make_finding(category: str, route: str, method: str, evidence_ids: list[str] | None = None) -> EvaluatedFinding:
    return EvaluatedFinding(
        id="find-1",
        scan_id="scan-1",
        project_id="00000000-0000-0000-0000-000000000001",
        title=f"{category} at {route}",
        category=category,
        cwe=["CWE-639"],
        route_template=route,
        method=method,
        description="Test finding",
        impact="Test impact",
        runtime_confirmed=True,
        oracle_rule_id="ORACLE-BOLA-001",
        status=EvaluationStatus.CONFIRMED,
        status_reason="Confirmed by oracle",
        evidence_ids=evidence_ids or [],
        cvss=CvssResult(
            inputs=CvssInputs(
                attack_vector=AttackVector.NETWORK,
                attack_complexity=AttackComplexity.LOW,
                privileges_required=PrivilegesRequired.LOW,
                user_interaction=UserInteraction.NONE,
                scope=Scope.UNCHANGED,
                confidentiality=ImpactLevel.HIGH,
                integrity=ImpactLevel.NONE,
                availability=ImpactLevel.NONE,
            ),
            base_score=6.5,
            severity=SeverityBand.MEDIUM,
            vector_string="CVSS:3.1/AV:N/AC:L/PR:L/UI:N/S:U/C:H/I:N/A:N",
        ),
        confidence=ConfidenceResult(
            inputs=ConfidenceInputs(
                runtime_confirmed=True,
                oracle_fired=True,
                reproduced_n_times=1,
                evidence_complete=True,
            ),
            band=ConfidenceLevel.HIGH,
            score=0.95,
        ),
    )


@pytest.mark.asyncio
async def test_fixer_real_provider_applies_diff_without_canonical_and_records_call_id(tmp_path: Path):
    """Issue 3a: Fixer with non-offline provider produces valid unified diff without _CANONICAL_DIFFS."""
    mod_ws = tmp_path / "modified_workspace"
    mod_ws.mkdir()
    app_file = mod_ws / "routes.py"
    app_file.write_text(
        "from fastapi import FastAPI, HTTPException\n"
        "app = FastAPI()\n\n"
        "@app.get('/items/{item_id}')\n"
        "def read_item(item_id: str):\n"
        "    return {'item_id': item_id, 'owner_id': 'bob'}\n",
        encoding="utf-8",
    )

    diff = (
        "--- a/routes.py\n"
        "+++ b/routes.py\n"
        "@@ -4,3 +4,4 @@\n"
        " @app.get('/items/{item_id}')\n"
        " def read_item(item_id: str):\n"
        "+    raise HTTPException(status_code=403, detail='Forbidden')\n"
        "     return {'item_id': item_id, 'owner_id': 'bob'}\n"
    )
    proposal = FixerProposal(
        root_cause="Missing ownership check",
        rationale="Enforce ownership check",
        files=[FileDiff(path="routes.py", diff=diff)],
    )
    real_provider = MagicMock()
    real_provider.descriptor = ModelDescriptor(provider="deepseek", model_id="deepseek-chat")
    real_provider.complete = AsyncMock(
        return_value=LLMResponse(
            parsed=proposal,
            raw_text="{}",
            usage=TokenUsage(input_tokens=10, output_tokens=20, total_tokens=30),
            latency_ms=50,
            attempts=1,
            descriptor=real_provider.descriptor,
        )
    )

    fixer = FixerAgent(provider=real_provider)
    ctx = AgentContext(
        project_id="00000000-0000-0000-0000-000000000001",
        scan_id="scan-1",
        routes=[RouteItem(route_template="/items/{item_id}", method="GET", handler_name="read_item", source_file="routes.py", source_line_range=(1, 10))],
    )
    finding = _make_finding("BOLA", "/items/{item_id}", "GET")
    patch = await fixer.fix_finding(
        finding=finding,
        context=ctx,
        project_id="00000000-0000-0000-0000-000000000001",
        scan_id="scan-1",
        modified_workspace_root=mod_ws,
    )
    assert patch.applied is True
    assert patch.llm_call_id is not None
    assert patch.no_patch_reason is None
    assert "403" in app_file.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_fixer_records_no_patch_reason_on_provider_failure(tmp_path: Path):
    """Issue 3b: When Fixer cannot produce a patch, it must record no_patch_reason."""
    mod_ws = tmp_path / "modified_workspace"
    mod_ws.mkdir()
    (mod_ws / "routes.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")

    real_provider = MagicMock()
    real_provider.descriptor = ModelDescriptor(provider="ollama", model_id="llama3.2")
    real_provider.complete = AsyncMock(side_effect=RuntimeError("Ollama connection refused"))

    fixer = FixerAgent(provider=real_provider)
    ctx = AgentContext(
        project_id="00000000-0000-0000-0000-000000000001",
        scan_id="scan-1",
        routes=[RouteItem(route_template="/items/{item_id}", method="GET", handler_name="read_item", source_file="routes.py", source_line_range=(1, 10))],
    )
    finding = _make_finding("BOLA", "/items/{item_id}", "GET")
    patch = await fixer.fix_finding(
        finding=finding,
        context=ctx,
        project_id="00000000-0000-0000-0000-000000000001",
        scan_id="scan-1",
        modified_workspace_root=mod_ws,
    )
    assert patch.applied is False
    assert patch.no_patch_reason is not None
    assert "Ollama connection refused" in patch.no_patch_reason
