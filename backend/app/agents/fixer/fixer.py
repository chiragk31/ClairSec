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
from app.llm.models import AgentName, LLMRequest, Message, TrustLevel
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
    ) -> None:
        self._provider = provider or MockLLMProvider()
        self._patch_repo = patch_repo or PatchRepository()
        self._workspace_manager = workspace_manager or WorkspaceManager()
        self._prompt_registry = prompt_registry or PromptRegistry()
        self._ledger = LLMCallLedger()
        self._emitter = emitter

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
        1. Resolve target source file from workspace inventory.
        2. Detect hallucinated paths without crashing.
        3. Ensure modified_workspace exists (isolated from scan_workspace).
        4. Generate unified diff proposal.
        5. Validate (path containment C2.1, C2.2, C2.4; diff size cap T8; AST parse T8).
        6. Apply patch atomically to modified_workspace/.
        7. Persist PatchRecord with validation data.
        """
        # Step 1 & 2: Resolve target source file from Builder inventory ONLY (not finding claims)
        inventory_files: set[str] = {r.source_file for r in context.routes if r.source_file}

        # Determine target file for finding
        target_file: str | None = None
        for r in context.routes:
            if r.route_template == finding.route_template and r.method == finding.method:
                target_file = r.source_file
                break

        if not target_file and finding.source_locations:
            target_file = finding.source_locations[0].get("file")

        # Fallback to main.py if in inventory
        if not target_file:
            if "main.py" in inventory_files:
                target_file = "main.py"
            elif inventory_files:
                target_file = sorted(inventory_files)[0]
            else:
                target_file = "main.py"

        # Initialize workspace
        if modified_workspace_root is not None:
            mod_root = Path(modified_workspace_root).resolve()
        else:
            mod_root = self._workspace_manager.create_modified_workspace(project_id)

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

        # Step 3: Read current target source content from modified_workspace
        target_abs = (mod_root / target_file).resolve()
        source_code = ""
        if target_abs.exists():
            try:
                source_code = target_abs.read_text(encoding="utf-8")
            except Exception as exc:
                logger.warning("Failed to read %s: %s", target_abs, exc)

        # Step 4: Generate patch proposal (Canonical baseline or LLM turn)
        root_cause = ""
        rationale = ""
        proposed_diff = ""
        llm_call_id: str | None = None

        cat = finding.category.upper()
        no_patch_reason: str | None = None
        if cat in _CANONICAL_DIFFS and is_offline_provider(self._provider):
            canon = _CANONICAL_DIFFS[cat]
            root_cause = canon["root_cause"]
            rationale = canon["rationale"]
            proposed_diff = canon["diff"]
        elif is_offline_provider(self._provider):
            no_patch_reason = (
                f"Offline/mock provider only has canonical patches for demo fixture categories, "
                f"not '{finding.category}'. Configure a live AI provider in Settings."
            )
        else:
            try:
                prompt_text = self._prompt_registry.get_prompt(
                    "fixer.generate_patch",
                    "v1",
                    category=finding.category,
                    cwe=",".join(finding.cwe),
                    route_template=finding.route_template,
                    method=finding.method,
                    description=finding.description,
                    impact=finding.impact,
                    file_path=target_file,
                    source_code=source_code[:16384],  # bounded excerpt
                )
                req = LLMRequest(
                    prompt_id="fixer.generate_patch",
                    prompt_version="v1",
                    system="You are a security patch generator. Emit valid unified diffs.",
                    messages=[Message(role="user", content=prompt_text)],
                    response_schema=FixerProposal,
                    trust=TrustLevel.QUARANTINED,
                    scan_id=scan_id,
                    agent=AgentName.FIXER,
                )
                resp = await self._provider.complete(request=req)
                call_rec = await self._ledger.record_call(request=req, response=resp)
                llm_call_id = call_rec.id
                if resp.malformed_output:
                    no_patch_reason = f"LLM returned malformed patch output: {resp.malformed_error or 'schema validation failed'}"
                elif resp.parsed and isinstance(resp.parsed, FixerProposal):
                    root_cause = resp.parsed.root_cause
                    rationale = resp.parsed.rationale
                    if resp.parsed.files:
                        proposed_diff = resp.parsed.files[0].diff
                        target_file = resp.parsed.files[0].path
                    else:
                        no_patch_reason = "LLM response did not include any file diffs."
                else:
                    no_patch_reason = "LLM response did not contain a valid FixerProposal."
            except Exception as exc:
                logger.warning("Fixer LLM call failed: %s", exc)
                no_patch_reason = f"LLM provider error during patch generation: {exc}"

        if not proposed_diff:
            record = PatchRecord(
                finding_id=finding.id,
                scan_id=scan_id,
                project_id=project_id,
                files=[],
                diff_stats=DiffStats(),
                rationale=rationale or "Failed to generate patch proposal",
                root_cause=root_cause or "Patch generation failure",
                prompt_version="v1.0",
                llm_call_id=llm_call_id,
                applied=False,
                apply_error="patch_generation_failed",
                no_patch_reason=no_patch_reason or "patch_generation_failed",
                workspace="modified",
                validation=PatchValidation(ast_parsed=False, path_check_passed=False, size_ok=False),
            )
            return await self._patch_repo.create(record)

        # Step 5 & 6: Validate and Apply via PatchEngine
        engine = PatchEngine(modified_root=mod_root, inventory_files=inventory_files)
        applied, validation, stats, _, apply_error = engine.evaluate_and_apply(
            rel_path=target_file,
            diff_text=proposed_diff,
            dry_run=False,
        )

        record = PatchRecord(
            finding_id=finding.id,
            scan_id=scan_id,
            project_id=project_id,
            files=[FileDiff(path=target_file, diff=proposed_diff)],
            diff_stats=stats,
            rationale=rationale,
            root_cause=root_cause,
            prompt_version="v1.0",
            llm_call_id=llm_call_id,
            applied=applied,
            applied_at=None,
            apply_error=apply_error,
            no_patch_reason=apply_error if not applied else None,
            workspace="modified",
            validation=validation,
        )

        if applied:
            from app.agents.fixer.schemas import _now_iso
            record.applied_at = _now_iso()

        return await self._patch_repo.create(record)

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
