"""
CVSS evidence-consistency gate (METHODOLOGY.md §4, RULES.md §2).

The Evaluator model may *select* CVSS v3.1 base metrics, but it may not select
metrics that contradict what platform code has already proven. A confirmed
finding means a deterministic oracle fired on live traffic and the platform
reproduced it independently; that fact carries a minimum impact for each
category (a confirmed path traversal leaked a file, so confidentiality cannot be
NONE). Request-derived facts are checked the same way: a reproduced request that
carried no credentials proves the attack needs no privileges, and every finding
here was produced over HTTP, so the attack vector is NETWORK.

This module is platform code. It never asks a model anything; it compares the
model's closed-enum choices to proven facts and reports each contradiction. The
caller replaces contradicted inputs with the deterministic category baseline.
"""
from __future__ import annotations

from typing import Any

from app.agents.evaluator.schemas import (
    AttackVector,
    CvssInputs,
    ImpactLevel,
    PrivilegesRequired,
)

# Which impact the oracle proves, per category. Each entry names the metric
# that must be at least LOW when a finding of that category is confirmed, and
# the plain fact the oracle established (used in the correction reason).
_PROVEN_IMPACT: dict[str, list[tuple[str, str]]] = {
    "PATH_TRAVERSAL": [("confidentiality", "oracle proved file contents outside the intended directory were returned")],
    "BOLA": [("confidentiality", "oracle proved another principal's object was returned")],
    "SECURITY_MISCONFIG": [("confidentiality", "oracle proved configuration or secret exposure to an unauthorised origin or caller")],
    "BOPLA_DATA_EXPOSURE": [("confidentiality", "oracle proved non-public properties were returned")],
    "BROKEN_AUTH": [("confidentiality", "oracle proved protected data was returned without valid authentication")],
    "SQL_INJECTION": [
        ("confidentiality", "oracle proved attacker-controlled SQL reached the database"),
        ("integrity", "oracle proved attacker-controlled SQL reached the database"),
    ],
    "INJECTION": [
        ("confidentiality", "oracle proved attacker-controlled input was interpreted as code or query"),
        ("integrity", "oracle proved attacker-controlled input was interpreted as code or query"),
    ],
    "BOPLA_MASS_ASSIGN": [("integrity", "oracle proved a non-writable property was persisted")],
    "BFLA": [("integrity", "oracle proved a privileged function executed for an unprivileged caller")],
}

_CREDENTIAL_HEADERS = ("authorization", "cookie", "x-api-key")


def _headers(request: dict[str, Any] | None) -> dict[str, str]:
    raw = (request or {}).get("headers") or {}
    if not isinstance(raw, dict):
        return {}
    return {str(k).lower(): str(v) for k, v in raw.items()}


def request_carries_credentials(request: dict[str, Any] | None) -> bool:
    """True when the reproduced request presented any credential header."""
    hdrs = _headers(request)
    return any(h in hdrs and hdrs[h].strip() for h in _CREDENTIAL_HEADERS)


def proven_impact_metrics(category: str) -> list[str]:
    """Metric names the oracle proves to be at least LOW for this category."""
    return [m for m, _ in _PROVEN_IMPACT.get(category.upper(), [])]


def find_contradictions(
    inputs: CvssInputs,
    *,
    category: str,
    reproduced_request: dict[str, Any] | None,
) -> list[str]:
    """
    Return every way ``inputs`` contradicts platform-proven facts for a confirmed
    finding. An empty list means the inputs are consistent with the evidence.
    """
    problems: list[str] = []

    for metric, fact in _PROVEN_IMPACT.get(category.upper(), []):
        if getattr(inputs, metric) == ImpactLevel.NONE:
            problems.append(f"{metric}=N but {fact}")

    if (
        inputs.confidentiality == ImpactLevel.NONE
        and inputs.integrity == ImpactLevel.NONE
        and inputs.availability == ImpactLevel.NONE
    ):
        problems.append("all impacts N but the finding is runtime-confirmed (a proven vulnerability has impact)")

    if inputs.attack_vector != AttackVector.NETWORK:
        problems.append(
            f"attack_vector={inputs.attack_vector.value} but the exploit was reproduced over HTTP (AV must be N)"
        )

    if (
        inputs.privileges_required != PrivilegesRequired.NONE
        and not request_carries_credentials(reproduced_request)
    ):
        problems.append(
            f"privileges_required={inputs.privileges_required.value} but the reproduced request carried no credentials"
        )

    return problems


def correction_reason(problems: list[str]) -> str:
    """Stable, human-readable reason recorded on the finding."""
    return "model_inputs_contradicted_oracle_evidence: " + "; ".join(problems)
