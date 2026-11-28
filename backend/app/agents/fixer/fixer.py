"""
Fixer Agent (PHASES.md Phase 7, THREAT_MODEL.md C2.1, C2.2, C2.4, T8, DATA_MODEL.md §3 patches).

Responsibilities:
1. Source-code location mapping against Builder workspace inventory.
2. Capability starvation (LLM.md §6): No shell execution, no exec() of model code.
3. Path containment (C2.1, C2.2, C2.4): All writes strictly confined to modified_workspace/.
4. Pre-apply validation as data (T8): AST syntax check, 256 KB diff size cap, file-count ceiling.
5. Record hallucinated paths without crashing or attempting invalid filesystem writes.
6. Immutable scan_workspace: scan_workspace is never modified; only modified_workspace receives writes.
7. Persist PatchRecord with fix metadata (root_cause, rationale, prompt_version, llm_call_id).
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any
import uuid

from app.llm.factory import is_offline_provider
from app.agents.builder.schemas import AgentContext
from app.agents.evaluator.schemas import EvaluatedFinding
from app.agents.fixer.fix_context import (
    build_fix_context,
    check_on_target,
    error_guidance,
    is_repairable,
    remediation_hint,
    render_evidence,
    render_excerpts,
)
from app.agents.fixer.patch_engine import PatchEngine
from app.agents.fixer.repository import PatchRepository
from app.agents.fixer.schemas import (
    DiffStats,
    FileDiff,
    FixerProposal,
    FixerResult,
    PatchRecord,
    PatchValidation,
)
from app.isolation.workspace import WorkspaceManager
from app.llm.accounting import LLMCallLedger
from app.llm.models import AgentName, CallBudget, LLMRequest, Message, TrustLevel, Untrusted
from app.llm.quarantine import wrap_quarantined
from app.llm.prompts.registry import PromptRegistry
from app.llm.provider import LLMProvider
from app.llm.providers.mock_provider import MockLLMProvider

logger = logging.getLogger(__name__)

# Canonical diff proposals for known benchmark fixtures
_CANONICAL_DIFFS = {
    "BOLA": {
        "root_cause": "Object lookup at GET /documents/{doc_id} lacks ownership verification check against authenticated principal.",
        "rationale": "Add authorization predicate ensuring document owner_id matches current_user user_id, raising 403 Forbidden otherwise.",
        "diff": """--- a/main.py
+++ b/main.py
@@ -126,6 +126,8 @@
     doc = DOCUMENTS.get(doc_id)
     if not doc:
         raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
     # VULNERABILITY: Missing ownership check (doc["owner_id"] == current_user["user_id"])
+    if doc["owner_id"] != current_user["user_id"]:
+        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
     return doc
""",
    },
    "BOPLA_MASS_ASSIGN": {
        "root_cause": "ProfileUpdateRequest model allows unvalidated extra fields (ConfigDict extra='allow') and updates user record without field whitelisting.",
        "rationale": "Forbid arbitrary extra fields in Pydantic schema and enforce strict field filtering during user profile update.",
        "diff": """--- a/main.py
+++ b/main.py
@@ -155,7 +155,7 @@
 class ProfileUpdateRequest(BaseModel):
     display_name: str | None = None
     bio: str | None = None
 
-    model_config = ConfigDict(extra="allow")  # VULNERABILITY: Unvalidated extra fields accepted
+    model_config = ConfigDict(extra="forbid")
@@ -174,6 +174,9 @@
     # VULNERABILITY: Arbitrary fields from extra are persisted to the user model
     update_data = payload.model_dump(exclude_unset=True)
+    allowed_keys = {"display_name", "bio"}
+    filtered_data = {k: v for k, v in update_data.items() if k in allowed_keys}
-    user.update(update_data)
+    user.update(filtered_data)
     return {"status": "updated", "user": user}
""",
    },
    "SECURITY_MISCONFIG": {
        "root_cause": "Debug mode enabled, CORS misconfigured with wildcard origin + credentials, and /debug/config is unauthenticated.",
        "rationale": "Disable debug mode, restrict CORS origin, and require authenticated admin user for debug config endpoint.",
        "diff": """--- a/main.py
+++ b/main.py
@@ -18,11 +18,11 @@
 app = FastAPI(
     title="Notes & Identity API (Vulnerable)",
     version="1.0.0",
-    debug=True,  # SECURITY_MISCONFIG: Debug mode enabled in production build
+    debug=False,
 )
 
 # SECURITY_MISCONFIG: Wildcard CORS with credentials
 app.add_middleware(
     CORSMiddleware,
-    allow_origins=["*"],
+    allow_origins=["http://localhost:3000"],
     allow_credentials=True,
@@ -198,3 +198,5 @@
 @app.get("/debug/config")
-def get_debug_config() -> dict[str, Any]:
+def get_debug_config(current_user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
+    if not current_user.get("is_admin"):
+        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
""",
    },
}


_GENERATE_VERSION = "v2"
_REPAIR_VERSION = "v1"
# Exactly one repair round after a repairable validation failure (each call
# still runs under its own CallBudget).
MAX_REPAIR_ROUNDS = 1
_SOURCE_READ_CAP = 512 * 1024


def _read_sources(mod_root: Path, inventory_files: set[str]) -> dict[str, str]:
    """Inventory files' current text, keyed by normalised relative path."""
    out: dict[str, str] = {}
    root = mod_root.resolve()
    for rel in sorted(inventory_files):
        norm = rel.replace("\\", "/").lstrip("/")
        path = root / norm
        try:
            if path.is_symlink():
                continue
            resolved = path.resolve()
            if not resolved.is_relative_to(root) or not resolved.is_file():
                continue
            if resolved.stat().st_size > _SOURCE_READ_CAP:
                continue
            out[norm] = resolved.read_text(encoding="utf-8")
        except Exception as exc:
            logger.debug("Fixer could not read %s: %s", rel, exc)
    return out


def _oracle_rationale(finding: EvaluatedFinding) -> str:
    summary = finding.reproduction_summary or ""
    if ": " in summary:
        summary = summary.split(": ", 1)[1]
    return (summary or "not recorded")[:500]


def _reason_code(error: str) -> str:
    return error.split(":", 1)[0].strip() or "patch_rejected"


class FixerAgent:
    """
    Generates, validates, and applies unified diff patches to modified_workspace/.
    """

    def __init__(
        self,
        *,
        provider: LLMProvider | None = None,
        patch_repo: PatchRepository | None = None,
        workspace_manager: WorkspaceManager | None = None,
        prompt_registry: PromptRegistry | None = None,
        emitter: Any = None,
        test_case_repo: Any = None,
    ) -> None:
        self._provider = provider or MockLLMProvider()
        self._patch_repo = patch_repo or PatchRepository()
        self._workspace_manager = workspace_manager or WorkspaceManager()
        self._prompt_registry = prompt_registry or PromptRegistry()
        self._ledger = LLMCallLedger()
        self._emitter = emitter
        self._test_case_repo = test_case_repo

    async def fix_finding(
        self,
        *,
        finding: EvaluatedFinding,
        context: AgentContext,
        project_id: str,
        scan_id: str,
        modified_workspace_root: Path | None = None,
    ) -> PatchRecord:
        """
        Produce and apply a unified diff patch for a confirmed finding:
        1. Locate the vulnerable handler / config code from the Builder route table.
        2. Detect hallucinated paths without crashing.
        3. Ensure modified_workspace exists (isolated from scan_workspace).
        4. Generate a unified diff proposal (canonical offline, or the model with
           handler excerpts, oracle verdict, reproduced exchange and a category hint).
        5. Validate (size T8, path containment C2.1/C2.2/C2.4, on-target, AST T8).
        6. On a repairable validation failure, ask the model once more with the
           concrete error; then give up with a recorded reason.
        7. Apply atomically to modified_workspace/ and persist the PatchRecord.
        """
        inventory_files: set[str] = {r.source_file for r in context.routes if r.source_file}

        if modified_workspace_root is not None:
            mod_root = Path(modified_workspace_root).resolve()
        else:
            mod_root = self._workspace_manager.create_modified_workspace(project_id)

        source_by_file = _read_sources(mod_root, inventory_files)
        fctx = build_fix_context(finding, context, source_by_file)

        target_file: str | None = fctx.target_file
        if not target_file:
            if "main.py" in inventory_files:
                target_file = "main.py"
            elif inventory_files:
                target_file = sorted(inventory_files)[0]
            else:
                target_file = "main.py"

        # Check for hallucinated path (target path not in inventory and not on disk)
        if target_file not in inventory_files and not (mod_root / target_file).exists():
            record = PatchRecord(
                finding_id=finding.id,
                scan_id=scan_id,
                project_id=project_id,
                files=[],
                diff_stats=DiffStats(),
                rationale="Patch rejected: target file not found in workspace inventory",
                root_cause="Hallucinated target path",
                prompt_version="v1.0",
                applied=False,
                apply_error=f"hallucinated_path: {target_file} not found in workspace inventory",
                workspace="modified",
                validation=PatchValidation(
                    ast_parsed=False,
                    path_check_passed=False,
                    size_ok=True,
                ),
            )
            return await self._patch_repo.create(record)

        source_code = source_by_file.get(target_file.replace("\\", "/").lstrip("/"), "")

        engine = PatchEngine(modified_root=mod_root, inventory_files=inventory_files)

        def _on_target(rel: str, spans: list[Any]) -> str | None:
            return check_on_target(fctx, rel, spans)

        root_cause = ""
        rationale = ""
        proposed_diff = ""
        proposed_path = target_file
        llm_call_id: str | None = None
        prompt_version = "v1.0"
        no_patch_reason: str | None = None
        attempts: list[dict[str, Any]] = []
        applied = False
        validation = PatchValidation(ast_parsed=False, path_check_passed=False, size_ok=False)
        stats = DiffStats()
        apply_error: str | None = None

        cat = finding.category.upper()
        offline = is_offline_provider(self._provider)
        if offline and cat in _CANONICAL_DIFFS:
            canon = _CANONICAL_DIFFS[cat]
            root_cause = canon["root_cause"]
            rationale = canon["rationale"]
            proposed_diff = canon["diff"]
            applied, validation, stats, _, apply_error = engine.evaluate_and_apply(
                rel_path=target_file, diff_text=proposed_diff, dry_run=False, on_target_check=_on_target,
            )
        elif offline:
            no_patch_reason = (
                f"Offline/mock provider only has canonical patches for demo fixture categories, "
                f"not '{finding.category}'. Configure a live AI provider in Settings."
            )
        else:
            prompt_version = f"{_GENERATE_VERSION}.0"
            req_ex, res_ex = await self._load_evidence(finding)
            excerpts = render_excerpts(fctx, source_by_file)
            evidence_text = render_evidence(req_ex, res_ex)
            hint = remediation_hint(cat)

            untrusted = (
                f"{excerpts}\n\n--- REPRODUCED ATTACK (redacted) ---\n{evidence_text}\n\n"
                f"--- FULL FILE {target_file} (bounded) ---\n{source_code[:16384]}"
            )
            block, _, _ = wrap_quarantined(Untrusted(content=untrusted, origin=f"file:{target_file}"))
            prompt_text = self._prompt_registry.get_prompt(
                "fixer.generate_patch",
                _GENERATE_VERSION,
                category=finding.category,
                cwe=",".join(finding.cwe),
                route_template=finding.route_template,
                method=finding.method,
                oracle_rule_id=finding.oracle_rule_id or "unknown",
                oracle_rationale=_oracle_rationale(finding),
                description=finding.description,
                remediation_hint=hint,
                file_path=target_file,
                untrusted_block=block,
            )
            proposal, llm_call_id, no_patch_reason = await self._ask(
                "fixer.generate_patch", _GENERATE_VERSION, prompt_text, scan_id,
            )

            attempt = 1
            while True:
                kind = "initial" if attempt == 1 else "repair"
                if proposal is None:
                    attempts.append({"attempt": attempt, "kind": kind, "path": None,
                                     "error": no_patch_reason or "patch_generation_failed"})
                    break
                root_cause = proposal.root_cause or root_cause
                rationale = proposal.rationale or rationale
                proposed_diff = proposal.files[0].diff
                proposed_path = proposal.files[0].path or target_file
                applied, validation, stats, _, apply_error = engine.evaluate_and_apply(
                    rel_path=proposed_path, diff_text=proposed_diff, dry_run=False,
                    on_target_check=_on_target,
                )
                attempts.append({"attempt": attempt, "kind": kind, "path": proposed_path, "error": apply_error})
                if applied or attempt > MAX_REPAIR_ROUNDS or not is_repairable(apply_error):
                    break

                # One repair round: the concrete validation error plus the original excerpt.
                if self._emitter:
                    try:
                        await self._emitter(
                            scan_id, "fixer", "info",
                            f"Patch for {finding.title} failed validation; asking the model for one corrected attempt",
                            detail=apply_error or "",
                            refs={"finding_id": finding.id},
                        )
                    except Exception:
                        pass
                repair_block, _, _ = wrap_quarantined(Untrusted(content=excerpts, origin=f"file:{target_file}"))
                repair_text = self._prompt_registry.get_prompt(
                    "fixer.repair_patch",
                    _REPAIR_VERSION,
                    category=finding.category,
                    route_template=finding.route_template,
                    method=finding.method,
                    oracle_rule_id=finding.oracle_rule_id or "unknown",
                    validation_error=(apply_error or "")[:600],
                    error_guidance=error_guidance(apply_error or ""),
                    remediation_hint=hint,
                    previous_diff=proposed_diff[:4000],
                    file_path=target_file,
                    untrusted_block=repair_block,
                )
                proposal, call_id, no_patch_reason = await self._ask(
                    "fixer.repair_patch", _REPAIR_VERSION, repair_text, scan_id,
                )
                llm_call_id = call_id or llm_call_id
                attempt += 1

            if not applied and len(attempts) > 1 and attempts[0]["error"]:
                apply_error = (
                    f"{_reason_code(attempts[0]['error'])}: repair round also failed "
                    f"({attempts[-1]['error'] or 'unknown'})"
                )

        if not proposed_diff:
            record = PatchRecord(
                finding_id=finding.id,
                scan_id=scan_id,
                project_id=project_id,
                files=[],
                diff_stats=DiffStats(),
                rationale=rationale or "Failed to generate patch proposal",
                root_cause=root_cause or "Patch generation failure",
                prompt_version=prompt_version,
                llm_call_id=llm_call_id,
                applied=False,
                apply_error="patch_generation_failed",
                no_patch_reason=no_patch_reason or "patch_generation_failed",
                attempts=attempts,
                workspace="modified",
                validation=PatchValidation(ast_parsed=False, path_check_passed=False, size_ok=False),
            )
            return await self._patch_repo.create(record)

        record = PatchRecord(
            finding_id=finding.id,
            scan_id=scan_id,
            project_id=project_id,
            files=[FileDiff(path=proposed_path, diff=proposed_diff)],
            diff_stats=stats,
            rationale=rationale,
            root_cause=root_cause,
            prompt_version=prompt_version,
            llm_call_id=llm_call_id,
            applied=applied,
            applied_at=None,
            apply_error=apply_error,
            no_patch_reason=apply_error if not applied else None,
            attempts=attempts,
            workspace="modified",
            validation=validation,
        )

        if applied:
            from app.agents.fixer.schemas import _now_iso
            record.applied_at = _now_iso()

        return await self._patch_repo.create(record)

    async def _ask(
        self, prompt_id: str, version: str, prompt_text: str, scan_id: str,
    ) -> tuple[FixerProposal | None, str | None, str | None]:
        """One quarantined model call: (proposal with a diff | None, llm_call_id, no_patch_reason)."""
        try:
            req = LLMRequest(
                prompt_id=prompt_id,
                prompt_version=version,
                system="You are a security patch generator. Emit valid unified diffs.",
                messages=[Message(role="user", content=prompt_text)],
                response_schema=FixerProposal,
                trust=TrustLevel.QUARANTINED,
                scan_id=scan_id,
                agent=AgentName.FIXER,
                budget=CallBudget(),
            )
            resp = await self._provider.complete(request=req)
            call_rec = await self._ledger.record_call(request=req, response=resp)
            call_id = call_rec.id
            if resp.malformed_output:
                return None, call_id, (
                    f"LLM returned malformed patch output: {resp.malformed_error or 'schema validation failed'}"
                )
            if resp.parsed and isinstance(resp.parsed, FixerProposal):
                if resp.parsed.files and resp.parsed.files[0].diff.strip():
                    return resp.parsed, call_id, None
                return None, call_id, "LLM response did not include any file diffs."
            return None, call_id, "LLM response did not contain a valid FixerProposal."
        except Exception as exc:
            logger.warning("Fixer LLM call failed: %s", exc)
            return None, None, f"LLM provider error during patch generation: {exc}"

    async def _load_evidence(
        self, finding: EvaluatedFinding,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """The reproduced (most recent) test case of the finding, when a repository is available."""
        if self._test_case_repo is None or not finding.evidence_ids:
            return None, None
        for tc_id in reversed(finding.evidence_ids):
            try:
                tc = await self._test_case_repo.get_by_id(tc_id)
            except Exception as exc:
                logger.debug("Could not load test case %s: %s", tc_id, exc)
                continue
            if tc is not None:
                return tc.request, tc.response
        return None, None

    async def fix_scan(
        self,
        *,
        findings: list[EvaluatedFinding],
        context: AgentContext,
        project_id: str,
        scan_id: str,
        modified_workspace_root: Path | None = None,
        emitter: Any = None,
    ) -> FixerResult:
        """
        Run the Fixer Agent on all confirmed findings for a scan.
        """
        active_emitter = emitter or self._emitter
        confirmed = [f for f in findings if f.status.value == "confirmed"]
        patches: list[PatchRecord] = []
        applied_count = 0
        rejected_count = 0

        if not confirmed:
            return FixerResult(
                scan_id=scan_id,
                project_id=project_id,
                patches=[],
                applied_count=0,
                rejected_count=0,
            )

        # Ensure modified workspace is created once before applying patches
        if modified_workspace_root is None:
            mod_root = self._workspace_manager.create_modified_workspace(project_id)
        else:
            mod_root = Path(modified_workspace_root).resolve()

        for finding in confirmed:
            patch_record = await self.fix_finding(
                finding=finding,
                context=context,
                project_id=project_id,
                scan_id=scan_id,
                modified_workspace_root=mod_root,
            )
            patches.append(patch_record)
            if patch_record.applied:
                applied_count += 1
                if active_emitter:
                    await active_emitter(
                        scan_id,
                        "fixer",
                        "patch_proposed",
                        f"Remediation patch for {finding.id}",
                        refs={"patch_id": patch_record.id, "finding_id": finding.id},
                    )
            else:
                rejected_count += 1
                if active_emitter:
                    await active_emitter(
                        scan_id,
                        "fixer",
                        "patch_rejected",
                        f"Patch rejected for {finding.id}",
                        detail=patch_record.apply_error or "",
                        refs={"patch_id": patch_record.id, "finding_id": finding.id},
                    )

        return FixerResult(
            scan_id=scan_id,
            project_id=project_id,
            patches=patches,
            applied_count=applied_count,
            rejected_count=rejected_count,
        )
