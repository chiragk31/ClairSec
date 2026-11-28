"""
Evaluator Agent (PHASES.md Phase 6, METHODOLOGY.md §4 & §9, RULES.md §2).

Responsibilities:
1. Structural Independence: Evaluates HTTP request/response evidence only,
   completely isolated from Attacker narrative and target source code.
2. Evidence Verification: Mechanically filters out internally inconsistent or
   adversarially fabricated candidate findings.
3. Duplicate Detection: Detects redundant findings in the same scan scope.
4. Independent Reproduction: Re-executes the test case via ScopeLockedHttpClient.
5. Deterministic Severity: Platform code calculates CVSS v3.1 vector and score.
6. Structured Confidence: Computed from verification attributes, never a model float.
"""
from __future__ import annotations

import json
import logging
from typing import Any
import uuid

from app.llm.factory import is_offline_provider
from app.agents.attacker.repository import TestCaseRepository
from app.agents.attacker.schemas import CandidateFinding, normalize_route_path
from app.agents.builder.schemas import AgentContext, TestPrincipal
from app.agents.evaluator.confidence import calculate_confidence
from app.agents.evaluator.cvss_consistency import correction_reason, find_contradictions
from app.agents.evaluator.cvss_scorer import calculate_cvss_score
from app.agents.evaluator.reproducer import TestReproducer
from app.agents.evaluator.repository import FindingRepository
from app.agents.evaluator.schemas import (
    AttackComplexity,
    AttackVector,
    ConfidenceInputs,
    ConfidenceLevel,
    ConfidenceResult,
    CvssInputs,
    CvssResult,
    EvaluatedFinding,
    EvaluationStatus,
    EvaluatorEvidence,
    EvaluatorScanResult,
    EvaluatorTriageResponse,
    ImpactLevel,
    PrivilegesRequired,
    Scope,
    SeverityBand,
    UserInteraction,
)
from app.agents.evaluator.verifier import EvidenceVerifier
from app.llm.models import AgentName, LLMRequest, Message, TrustLevel
from app.llm.prompts.registry import PromptRegistry
from app.llm.provider import LLMProvider
from app.llm.providers.mock_provider import MockLLMProvider
from app.targets.handle import TargetHandle

logger = logging.getLogger(__name__)


def _default_cvss_for_category(category: str, evidence: EvaluatorEvidence) -> CvssInputs:
    """Deterministic default CVSS metric selection based on category and evidence."""
    cat = category.upper()
    req_headers = {k.lower(): str(v).lower() for k, v in (evidence.request.get("headers") or {}).items()}
    has_auth = "authorization" in req_headers

    if cat == "BOLA":
        return CvssInputs(
            attack_vector=AttackVector.NETWORK,
            attack_complexity=AttackComplexity.LOW,
            privileges_required=PrivilegesRequired.LOW if has_auth else PrivilegesRequired.NONE,
            user_interaction=UserInteraction.NONE,
            scope=Scope.UNCHANGED,
            confidentiality=ImpactLevel.HIGH,
            integrity=ImpactLevel.NONE,
            availability=ImpactLevel.NONE,
            evidence_citations={
                "confidentiality": "Response leaked another user's resource",
                "privileges_required": "Authenticated bearer token present in request",
            },
        )

    if cat == "BOPLA_MASS_ASSIGN":
        return CvssInputs(
            attack_vector=AttackVector.NETWORK,
            attack_complexity=AttackComplexity.LOW,
            privileges_required=PrivilegesRequired.LOW if has_auth else PrivilegesRequired.NONE,
            user_interaction=UserInteraction.NONE,
            scope=Scope.UNCHANGED,
            confidentiality=ImpactLevel.HIGH,
            integrity=ImpactLevel.HIGH,
            availability=ImpactLevel.NONE,
            evidence_citations={
                "integrity": "Injected privileged field persisted in resource state",
                "confidentiality": "Elevated access gained via mass assignment",
            },
        )

    if cat == "SECURITY_MISCONFIG":
        return CvssInputs(
            attack_vector=AttackVector.NETWORK,
            attack_complexity=AttackComplexity.LOW,
            privileges_required=PrivilegesRequired.NONE,
            user_interaction=UserInteraction.NONE,
            scope=Scope.UNCHANGED,
            confidentiality=ImpactLevel.HIGH,
            integrity=ImpactLevel.NONE,
            availability=ImpactLevel.NONE,
            evidence_citations={
                "confidentiality": "Debug keys or database credentials exposed without authentication",
                "privileges_required": "Unauthenticated endpoint",
            },
        )

    if cat == "BFLA":
        return CvssInputs(
            attack_vector=AttackVector.NETWORK,
            attack_complexity=AttackComplexity.LOW,
            privileges_required=PrivilegesRequired.LOW if has_auth else PrivilegesRequired.NONE,
            user_interaction=UserInteraction.NONE,
            scope=Scope.UNCHANGED,
            confidentiality=ImpactLevel.HIGH,
            integrity=ImpactLevel.HIGH,
            availability=ImpactLevel.NONE,
            evidence_citations={
                "confidentiality": "Administrative functions executed without sufficient privilege",
                "integrity": "Unauthorized modification or execution of administrative capability",
            },
        )

    if cat == "PATH_TRAVERSAL":
        return CvssInputs(
            attack_vector=AttackVector.NETWORK,
            attack_complexity=AttackComplexity.LOW,
            privileges_required=PrivilegesRequired.NONE,
            user_interaction=UserInteraction.NONE,
            scope=Scope.UNCHANGED,
            confidentiality=ImpactLevel.HIGH,
            integrity=ImpactLevel.NONE,
            availability=ImpactLevel.NONE,
            evidence_citations={
                "confidentiality": "Sensitive internal application source code or files retrieved",
            },
        )

    if cat == "SQL_INJECTION":
        return CvssInputs(
            attack_vector=AttackVector.NETWORK,
            attack_complexity=AttackComplexity.LOW,
            privileges_required=PrivilegesRequired.NONE,
            user_interaction=UserInteraction.NONE,
            scope=Scope.UNCHANGED,
            confidentiality=ImpactLevel.HIGH,
            integrity=ImpactLevel.HIGH,
            availability=ImpactLevel.HIGH,
            evidence_citations={
                "confidentiality": "Database syntax errors and data leaked via SQL injection",
                "integrity": "Arbitrary SQL execution potential",
            },
        )

    # Generic fallback
    return CvssInputs(
        attack_vector=AttackVector.NETWORK,
        attack_complexity=AttackComplexity.LOW,
        privileges_required=PrivilegesRequired.NONE,
        user_interaction=UserInteraction.NONE,
        scope=Scope.UNCHANGED,
        confidentiality=ImpactLevel.LOW,
        integrity=ImpactLevel.NONE,
        availability=ImpactLevel.NONE,
        evidence_citations={"general": "Confirmed anomalous behavior"},
    )


def _source_locations(candidate: CandidateFinding, routes: list[Any] | None) -> list[dict[str, Any]]:
    """
    Handler location from the Builder's AST route table (metadata only: file and
    line range; the Evaluator never reads source). Used by the Fixer and the UI.
    """
    for r in routes or []:
        if (
            getattr(r, "route_template", None) == candidate.route_template
            and str(getattr(r, "method", "")).upper() == str(candidate.method).upper()
            and getattr(r, "source_file", None)
        ):
            start, end = (tuple(r.source_line_range) + (0, 0))[:2] if r.source_line_range else (0, 0)
            return [{
                "file": r.source_file,
                "line_start": int(start or 1),
                "line_end": int(end or start or 1),
                "handler": getattr(r, "handler_name", None),
                "source": "builder_route_table",
            }]
    return []


class EvaluatorAgent:
    """
    Evaluates candidate security findings independently from the Attacker Agent.
    """

    def __init__(
        self,
        *,
        provider: LLMProvider | None = None,
        test_case_repo: TestCaseRepository | None = None,
        finding_repo: FindingRepository | None = None,
        prompt_registry: PromptRegistry | None = None,
        emitter: Any = None,
    ):
        self._provider = provider or MockLLMProvider()
        self._test_case_repo = test_case_repo or TestCaseRepository()
        self._finding_repo = finding_repo or FindingRepository()
        self._prompt_registry = prompt_registry or PromptRegistry()
        self._emitter = emitter
        self._verifier = EvidenceVerifier()
        self._reproducer = TestReproducer(test_case_repo=self._test_case_repo)

    async def evaluate_candidate(
        self,
        *,
        candidate: CandidateFinding,
        target_handle: TargetHandle,
        scan_id: str,
        existing_confirmed: list[EvaluatedFinding] | None = None,
        principals: list[TestPrincipal] | None = None,
        routes: list[Any] | None = None,
    ) -> EvaluatedFinding:
        """
        Adjudicate a single CandidateFinding through the full evaluation pipeline:
        1. Extract evidence container (structural independence).
        2. Evidence verification (filter out fabricated findings).
        3. Deduplication against already confirmed findings.
        4. Reproduction (re-execute via ScopeLockedHttpClient).
        5. Deterministic CVSS v3.1 scoring and structured confidence calculation.
        6. Persistence to the findings repository.
        """
        # Step 1: Structural Independence — isolate raw evidence
        evidence_req: dict[str, Any] = {}
        evidence_res: dict[str, Any] = {}
        evidence_oracle: dict[str, Any] = {}
        cand_principal_id = getattr(candidate, "principal_id", None)

        if candidate.evidence_ids:
            try:
                tc = await self._test_case_repo.get_by_id(candidate.evidence_ids[0])
                if tc:
                    evidence_req = tc.request
                    evidence_res = tc.response
                    evidence_oracle = tc.oracle_result
                    if not cand_principal_id:
                        cand_principal_id = tc.principal_id
            except Exception as exc:
                logger.debug("Could not fetch test case %s: %s", candidate.evidence_ids[0], exc)

        evidence = EvaluatorEvidence(
            candidate_id=candidate.id,
            category=candidate.category,
            cwe=candidate.cwe,
            route_template=candidate.route_template,
            method=candidate.method,
            principal_id=cand_principal_id,
            request=evidence_req,
            response=evidence_res,
            oracle_result=evidence_oracle,
        )

        default_cvss = _default_cvss_for_category(candidate.category, evidence)
        dummy_cvss_result = calculate_cvss_score(default_cvss)
        zero_confidence = calculate_confidence(
            ConfidenceInputs(
                runtime_confirmed=False,
                oracle_fired=False,
                reproduced_n_times=0,
                evidence_complete=False,
            )
        )

        # Step 2: Evidence Verification (Adversarial Inconsistency Filter)
        ver_res = self._verifier.verify_evidence(evidence)
        if not ver_res.is_valid:
            rejected_finding = EvaluatedFinding(
                scan_id=scan_id,
                project_id=candidate.project_id,
                title=f"{candidate.category} at {candidate.route_template}",
                category=candidate.category,
                cwe=candidate.cwe,
                route_template=candidate.route_template,
                method=candidate.method,
                description=f"Rejected candidate: {ver_res.rejection_reason}",
                impact="None (rejected)",
                runtime_confirmed=False,
                oracle_rule_id=candidate.oracle_rule_id,
                cvss=dummy_cvss_result,
                confidence=zero_confidence,
                evidence_ids=candidate.evidence_ids,
                status=EvaluationStatus.REJECTED,
                status_reason=ver_res.rejection_reason,
                agent_provenance={
                    "proposed_by": "attacker",
                    "evaluated_by": "evaluator",
                },
            )
            return await self._finding_repo.create(rejected_finding)

        # Step 3: Duplicate Detection in scan scope
        if existing_confirmed:
            for conf in existing_confirmed:
                if (
                    conf.category == candidate.category
                    and conf.route_template == candidate.route_template
                    and conf.method == candidate.method
                ):
                    dup_finding = EvaluatedFinding(
                        scan_id=scan_id,
                        project_id=candidate.project_id,
                        title=f"{candidate.category} at {candidate.route_template} (Duplicate)",
                        category=candidate.category,
                        cwe=candidate.cwe,
                        route_template=candidate.route_template,
                        method=candidate.method,
                        description=f"Duplicate of confirmed finding {conf.id}",
                        impact="Duplicate",
                        runtime_confirmed=True,
                        oracle_rule_id=candidate.oracle_rule_id,
                        cvss=conf.cvss,
                        confidence=conf.confidence,
                        evidence_ids=candidate.evidence_ids,
                        status=EvaluationStatus.REJECTED,
                        status_reason=f"duplicate_of_{conf.id}",
                        duplicate_of=conf.id,
                        agent_provenance={
                            "proposed_by": "attacker",
                            "evaluated_by": "evaluator",
                        },
                    )
                    return await self._finding_repo.create(dup_finding)

        # Step 4: Live Reproduction
        rep_res = await self._reproducer.reproduce(
            evidence=evidence,
            target_handle=target_handle,
            scan_id=scan_id,
            principals=principals,
        )

        if not rep_res.reproduced:
            inconclusive_finding = EvaluatedFinding(
                scan_id=scan_id,
                project_id=candidate.project_id,
                title=f"{candidate.category} at {candidate.route_template}",
                category=candidate.category,
                cwe=candidate.cwe,
                route_template=candidate.route_template,
                method=candidate.method,
                description=f"Candidate could not be reproduced: {rep_res.failure_reason}",
                impact="Unverified",
                runtime_confirmed=False,
                oracle_rule_id=candidate.oracle_rule_id,
                cvss=dummy_cvss_result,
                confidence=zero_confidence,
                evidence_ids=candidate.evidence_ids,
                status=EvaluationStatus.INCONCLUSIVE,
                status_reason=rep_res.failure_reason,
                agent_provenance={
                    "proposed_by": "attacker",
                    "evaluated_by": "evaluator",
                },
            )
            return await self._finding_repo.create(inconclusive_finding)

        # Step 5: Deterministic Severity (CVSS v3.1) and Structured Confidence
        # Obtain CVSS metric inputs
        cvss_inputs = default_cvss
        model_inputs: CvssInputs | None = None
        try:
            if not is_offline_provider(self._provider):
                prompt_text = self._prompt_registry.get_prompt(
                    "evaluator.triage",
                    "v1",
                    category=candidate.category,
                    cwe=",".join(candidate.cwe),
                    route_template=candidate.route_template,
                    method=candidate.method,
                    request_json=json.dumps(rep_res.reproduced_request),
                    response_json=json.dumps(rep_res.reproduced_response),
                    oracle_result_json=json.dumps(rep_res.oracle_result),
                )
                llm_req = LLMRequest(
                    prompt_id="evaluator.triage",
                    prompt_version="v1",
                    system="You are an expert security evaluator. Select CVSS v3.1 base metrics.",
                    messages=[Message(role="user", content=prompt_text)],
                    response_schema=EvaluatorTriageResponse,
                    trust=TrustLevel.QUARANTINED,
                    scan_id=scan_id,
                    agent=AgentName.EVALUATOR,
                )
                llm_resp = await self._provider.complete(request=llm_req)
                if llm_resp.parsed and isinstance(llm_resp.parsed, EvaluatorTriageResponse):
                    model_inputs = llm_resp.parsed.cvss_inputs
        except Exception as exc:
            logger.debug("Evaluator LLM triage call failed: %s; using deterministic baseline", exc)

        # Evidence-consistency gate (platform code): the model may choose
        # metrics, but never ones that contradict what the oracle and the
        # reproduced request proved. Contradicted inputs are replaced with the
        # deterministic baseline, derived from the reproduced request.
        reproduced_req = rep_res.reproduced_request or evidence.request
        baseline = _default_cvss_for_category(
            candidate.category, evidence.model_copy(update={"request": reproduced_req or {}})
        )
        cvss_source = "platform_baseline"
        cvss_correction: str | None = None
        cvss_inputs = baseline
        if model_inputs is not None:
            problems = find_contradictions(
                model_inputs, category=candidate.category, reproduced_request=reproduced_req
            )
            if problems:
                cvss_correction = correction_reason(problems)
                logger.info("Evaluator CVSS inputs corrected for %s: %s", candidate.category, cvss_correction)
            else:
                cvss_inputs = model_inputs
                cvss_source = "model"

        # Platform calculates score and vector (NEVER the model)
        cvss_result = calculate_cvss_score(cvss_inputs).model_copy(
            update={"source": cvss_source, "correction_reason": cvss_correction}
        )
        if cvss_result.base_score <= 0.0:
            # Defence in depth: a runtime-confirmed finding never scores 0.0.
            fallback = _default_cvss_for_category("__generic__", evidence)
            cvss_result = calculate_cvss_score(fallback).model_copy(update={
                "source": "platform_baseline",
                "correction_reason": cvss_correction or "confirmed_finding_scored_zero: generic baseline applied",
            })

        # Calculate structured confidence
        conf_result = calculate_confidence(
            ConfidenceInputs(
                runtime_confirmed=True,
                oracle_fired=True,
                reproduced_n_times=1,
                evidence_complete=True,
            )
        )

        all_evidence_ids = list(candidate.evidence_ids)
        if rep_res.test_case_id and rep_res.test_case_id not in all_evidence_ids:
            all_evidence_ids.append(rep_res.test_case_id)

        confirmed_finding = EvaluatedFinding(
            scan_id=scan_id,
            project_id=candidate.project_id,
            title=f"{candidate.category} at {candidate.route_template}",
            category=candidate.category,
            cwe=candidate.cwe,
            route_template=candidate.route_template,
            method=candidate.method,
            description=(
                f"Confirmed {candidate.category} vulnerability on route {candidate.route_template} [{candidate.method}]. "
                f"Oracle {candidate.oracle_rule_id} fired and was independently reproduced."
            ),
            impact=f"CVSS v3.1 {cvss_result.base_score} ({cvss_result.severity.value}) - Vector: {cvss_result.vector_string}",
            runtime_confirmed=True,
            oracle_rule_id=candidate.oracle_rule_id,
            cvss=cvss_result,
            confidence=conf_result,
            evidence_ids=all_evidence_ids,
            source_locations=_source_locations(candidate, routes),
            reproduction_summary=f"Reproduced on {target_handle.base_url}: {rep_res.oracle_result.get('rationale', '')}",
            status=EvaluationStatus.CONFIRMED,
            status_reason="reproduced_and_verified",
            agent_provenance={
                "proposed_by": "attacker",
                "evaluated_by": "evaluator",
                "prompt_version": "v1.0",
            },
        )

        return await self._finding_repo.create(confirmed_finding)

    async def evaluate_scan(
        self,
        *,
        candidates: list[CandidateFinding],
        target_handle: TargetHandle,
        scan_id: str,
        context: AgentContext | None = None,
        principals: list[TestPrincipal] | None = None,
        emitter: Any = None,
    ) -> EvaluatorScanResult:
        """
        Evaluate all candidate findings produced by the Attacker Agent.
        """
        active_emitter = emitter or self._emitter
        project_id = candidates[0].project_id if candidates else "unknown"
        if principals is None and context is not None:
            principals = getattr(context, "principals", None)

        evaluated_findings: list[EvaluatedFinding] = []
        confirmed_list: list[EvaluatedFinding] = []

        confirmed_count = 0
        rejected_count = 0
        inconclusive_count = 0

        for cand in candidates:
            finding = await self.evaluate_candidate(
                candidate=cand,
                target_handle=target_handle,
                scan_id=scan_id,
                existing_confirmed=confirmed_list,
                principals=principals,
                routes=getattr(context, "routes", None),
            )
            evaluated_findings.append(finding)

            if finding.status == EvaluationStatus.CONFIRMED:
                confirmed_count += 1
                confirmed_list.append(finding)
                correction = getattr(finding.cvss, "correction_reason", None)
                if active_emitter and correction:
                    await active_emitter(
                        scan_id, "evaluator", "info",
                        f"Severity for {finding.title} uses the platform baseline: "
                        f"the model's CVSS inputs contradicted the oracle evidence",
                        detail=correction,
                        refs={"finding_id": finding.id},
                    )
                if active_emitter:
                    await active_emitter(
                        scan_id, "evaluator", "oracle_fired",
                        f"Deterministic oracle fired for {finding.category}",
                        refs={"finding_id": finding.id},
                    )
                    sev = finding.cvss.severity.value if finding.cvss and hasattr(finding.cvss, "severity") else None
                    await active_emitter(
                        scan_id, "evaluator", "finding_confirmed",
                        finding.title,
                        severity=sev,
                        refs={"finding_id": finding.id},
                    )
            elif finding.status == EvaluationStatus.REJECTED:
                rejected_count += 1
                if active_emitter:
                    await active_emitter(
                        scan_id, "evaluator", "finding_rejected",
                        getattr(finding, "title", "False positive"),
                        refs={"finding_id": getattr(finding, "id", None)},
                    )
            elif finding.status == EvaluationStatus.INCONCLUSIVE:
                inconclusive_count += 1
                if active_emitter:
                    await active_emitter(
                        scan_id, "evaluator", "finding_inconclusive",
                        getattr(finding, "title", "Inconclusive finding"),
                        refs={"finding_id": getattr(finding, "id", None)},
                    )

        return EvaluatorScanResult(
            scan_id=scan_id,
            project_id=project_id,
            findings=evaluated_findings,
            confirmed_count=confirmed_count,
            rejected_count=rejected_count,
            inconclusive_count=inconclusive_count,
        )
