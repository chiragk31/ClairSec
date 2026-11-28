"""
CVSS evidence-consistency gate (METHODOLOGY.md §4, RULES.md §2).

A small local model selected CVSS inputs of all-NONE for a runtime-confirmed
PATH_TRAVERSAL, which the platform then faithfully scored 0.0 / NONE. These
tests pin the platform-code gate that rejects model inputs contradicting what
the oracle proved and falls back to the deterministic category baseline.
"""
from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.agents.attacker.repository import TestCaseRepository
from app.agents.attacker.schemas import CandidateFinding
from app.agents.evaluator.cvss_consistency import find_contradictions
from app.agents.evaluator.evaluator import EvaluatorAgent
from app.agents.evaluator.repository import FindingRepository
from app.agents.evaluator.reproducer import ReproductionResult
from app.agents.evaluator.schemas import (
    AttackVector,
    CvssInputs,
    EvaluationStatus,
    EvaluatorTriageResponse,
    ImpactLevel,
    PrivilegesRequired,
    SeverityBand,
)
from app.agents.evaluator.verifier import EvidenceVerificationResult
from app.llm.models import LLMResponse, ModelDescriptor

ALL_NONE = CvssInputs(
    attack_vector=AttackVector.NETWORK,
    privileges_required=PrivilegesRequired.NONE,
    confidentiality=ImpactLevel.NONE,
    integrity=ImpactLevel.NONE,
    availability=ImpactLevel.NONE,
)


class _FakeProvider:
    """A non-offline provider that returns fixed CVSS inputs (no network)."""

    configured_offline = False
    descriptor = ModelDescriptor(provider="ollama", model_id="tiny-local")

    def __init__(self, inputs: CvssInputs):
        self._inputs = inputs
        self.calls = 0

    async def complete(self, *, request):
        self.calls += 1
        return LLMResponse(
            parsed=EvaluatorTriageResponse(cvss_inputs=self._inputs, rationale="model choice"),
            descriptor=self.descriptor,
        )


class _Handle:
    base_url = "http://127.0.0.1:1"


def _agent(inputs: CvssInputs, reproduced_request: dict[str, Any]) -> tuple[EvaluatorAgent, _FakeProvider]:
    provider = _FakeProvider(inputs)
    agent = EvaluatorAgent(
        provider=provider,
        test_case_repo=TestCaseRepository(),
        finding_repo=FindingRepository(),
    )

    class _Verifier:
        def verify_evidence(self, evidence):
            return EvidenceVerificationResult(is_valid=True)

    class _Reproducer:
        async def reproduce(self, **kwargs):
            return ReproductionResult(
                reproduced=True,
                reproduced_request=reproduced_request,
                reproduced_response={"status": 200, "body": "from fastapi import FastAPI"},
                oracle_result={"fired": True, "rule_id": "PATH_TRAVERSAL_FILE_LEAK", "rationale": "source leaked"},
                test_case_id="tc-rep",
            )

    agent._verifier = _Verifier()
    agent._reproducer = _Reproducer()
    return agent, provider


def _candidate(category: str, route: str = "/files/{filename}") -> CandidateFinding:
    return CandidateFinding(
        scan_id="s1",
        project_id="p1",
        title=f"{category} at {route}",
        category=category,
        cwe=["CWE-22"],
        route_template=route,
        method="GET",
        description="candidate",
        impact="?",
        runtime_confirmed=True,
        oracle_rule_id="PATH_TRAVERSAL_FILE_LEAK",
        evidence_ids=[],
        status="candidate",
    )


_UNAUTH_REQ = {"method": "GET", "url_path": "/files/..%2fapp/main.py", "headers": {}}


@pytest.mark.asyncio
async def test_all_none_model_inputs_for_path_traversal_fall_back_to_baseline():
    agent, provider = _agent(ALL_NONE, _UNAUTH_REQ)
    events: list[tuple] = []

    async def emitter(scan_id, agent_name, kind, title, **kw):
        events.append((kind, title, kw))

    res = await agent.evaluate_scan(
        candidates=[_candidate("PATH_TRAVERSAL")], target_handle=_Handle(), scan_id=str(uuid.uuid4()),
        emitter=emitter,
    )
    f = res.findings[0]
    assert provider.calls == 1
    assert f.status == EvaluationStatus.CONFIRMED
    assert f.cvss.base_score > 0.0
    assert f.cvss.severity != SeverityBand.NONE
    assert f.cvss.inputs.confidentiality != ImpactLevel.NONE
    assert f.cvss.source == "platform_baseline"
    assert f.cvss.correction_reason.startswith("model_inputs_contradicted_oracle_evidence:")
    assert "confidentiality=N" in f.cvss.correction_reason
    info = [e for e in events if e[0] == "info"]
    assert info and "baseline" in info[0][1].lower()


@pytest.mark.asyncio
async def test_consistent_model_inputs_are_kept_with_source_model():
    model_inputs = CvssInputs(
        attack_vector=AttackVector.NETWORK,
        privileges_required=PrivilegesRequired.NONE,
        confidentiality=ImpactLevel.LOW,
        integrity=ImpactLevel.NONE,
        availability=ImpactLevel.NONE,
    )
    agent, _ = _agent(model_inputs, _UNAUTH_REQ)
    f = await agent.evaluate_candidate(candidate=_candidate("PATH_TRAVERSAL"), target_handle=_Handle(), scan_id="s1")
    assert f.cvss.source == "model"
    assert f.cvss.correction_reason is None
    assert f.cvss.inputs.confidentiality == ImpactLevel.LOW
    assert f.cvss.vector_string == "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:L/I:N/A:N"
    assert f.cvss.base_score == 5.3


@pytest.mark.asyncio
async def test_privileges_required_contradiction_is_rejected():
    model_inputs = CvssInputs(
        attack_vector=AttackVector.NETWORK,
        privileges_required=PrivilegesRequired.HIGH,
        confidentiality=ImpactLevel.HIGH,
    )
    agent, _ = _agent(model_inputs, _UNAUTH_REQ)
    f = await agent.evaluate_candidate(candidate=_candidate("PATH_TRAVERSAL"), target_handle=_Handle(), scan_id="s1")
    assert f.cvss.source == "platform_baseline"
    assert "privileges_required=H" in f.cvss.correction_reason
    assert f.cvss.inputs.privileges_required == PrivilegesRequired.NONE


def test_privileges_required_low_allowed_when_request_has_credentials():
    inputs = CvssInputs(privileges_required=PrivilegesRequired.LOW, confidentiality=ImpactLevel.HIGH)
    req = {"headers": {"Authorization": "Bearer t"}}
    assert find_contradictions(inputs, category="BOLA", reproduced_request=req) == []
    assert find_contradictions(inputs, category="BOLA", reproduced_request={"headers": {}}) != []


def test_category_integrity_and_vector_rules():
    c_only = CvssInputs(confidentiality=ImpactLevel.HIGH)
    assert any("integrity=N" in p for p in find_contradictions(c_only, category="BOPLA_MASS_ASSIGN", reproduced_request={}))
    assert any("integrity=N" in p for p in find_contradictions(c_only, category="BFLA", reproduced_request={}))
    assert any("integrity=N" in p for p in find_contradictions(c_only, category="SQL_INJECTION", reproduced_request={}))
    local = CvssInputs(attack_vector=AttackVector.LOCAL, confidentiality=ImpactLevel.HIGH)
    assert any("attack_vector=L" in p for p in find_contradictions(local, category="BOLA", reproduced_request={}))


@pytest.mark.asyncio
async def test_finding_api_shape_surfaces_cvss_source_and_correction():
    from app.services.scan_service import _cvss_payload

    agent, _ = _agent(ALL_NONE, _UNAUTH_REQ)
    f = await agent.evaluate_candidate(candidate=_candidate("SECURITY_MISCONFIG", "/api/debug/config"),
                                       target_handle=_Handle(), scan_id="s1")
    payload = _cvss_payload(f)
    assert payload["source"] == "platform_baseline"
    assert payload["correctionReason"].startswith("model_inputs_contradicted_oracle_evidence")
    assert payload["baseScore"] > 0
    assert payload["vector"].startswith("CVSS:3.1/AV:N")


@pytest.mark.asyncio
async def test_demo_fixture_severities_unchanged():
    """Offline demo: BOLA medium, mass assignment high, misconfig high, all baseline."""
    from pathlib import Path

    from app.agents.attacker.attacker import AttackerAgent
    from app.agents.builder.builder import BuilderAgent
    from app.targets.handle import LocalFixtureTargetHandle

    fixture = Path(__file__).parent / "fixtures" / "vulnerable_fastapi_app"
    handle = LocalFixtureTargetHandle(fixture_dir=fixture)
    await handle.start()
    try:
        scan_id = str(uuid.uuid4())
        ctx = await BuilderAgent().build_context(
            project_id="vulnerable_fastapi_app", scan_id=scan_id, project_dir=fixture, target_handle=handle,
        )
        repo = TestCaseRepository()
        att = await AttackerAgent(test_case_repo=repo).run_scan(context=ctx, target_handle=handle)
        res = await EvaluatorAgent(test_case_repo=repo, finding_repo=FindingRepository()).evaluate_scan(
            candidates=att.findings, target_handle=handle, scan_id=scan_id,
        )
    finally:
        await handle.stop()
    sev = {f.category: f.cvss.severity for f in res.confirmed_findings}
    assert sev == {
        "BOLA": SeverityBand.MEDIUM,
        "BOPLA_MASS_ASSIGN": SeverityBand.HIGH,
        "SECURITY_MISCONFIG": SeverityBand.HIGH,
    }
    assert all(f.cvss.source == "platform_baseline" and f.cvss.correction_reason is None
               for f in res.confirmed_findings)
