"""
Fixer quality with weak models (LLM.md §6, RULES.md §2, METHODOLOGY.md §5).

A small local model proposed "tighten CORS" for a confirmed PATH_TRAVERSAL and
an admin-key change on another endpoint for an exposed debug route. These tests
pin the platform-side defences, using a scripted provider (no network):

- the prompt carries the vulnerable handler, config code, oracle and evidence;
- a patch that edits code away from the vulnerable location is rejected before
  apply as "patch_off_target";
- exactly one repair round is made with the concrete validation error;
- an applied-but-irrelevant patch is never reported fixed (Verifier: unresolved).
"""
from __future__ import annotations

from pathlib import Path
import shutil
import uuid

import pytest

from app.agents.attacker.repository import TestCaseRepository
from app.agents.attacker.schemas import TestCaseRecord
from app.agents.builder.schemas import AgentContext, RouteItem
from app.agents.evaluator.schemas import (
    ConfidenceInputs,
    ConfidenceLevel,
    ConfidenceResult,
    CvssInputs,
    CvssResult,
    EvaluatedFinding,
    EvaluationStatus,
    SeverityBand,
)
from app.agents.fixer.fixer import FixerAgent
from app.agents.fixer.repository import PatchRepository
from app.agents.fixer.schemas import FileDiff, FixerProposal
from app.llm.models import LLMResponse, ModelDescriptor

APP_SRC = '''from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse

app = FastAPI(title="Music")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = Path(__file__).parent / "media"


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/songs")
def list_songs():
    return [{"id": 1, "title": "One"}]


@app.get("/albums")
def list_albums():
    return [{"id": 1, "title": "First"}]


@app.get("/artists")
def list_artists():
    return [{"id": 1, "name": "Someone"}]


@app.get("/files/{filename}")
def read_file(filename: str):
    path = BASE_DIR / filename
    if not path.exists():
        raise HTTPException(status_code=404, detail="not found")
    return PlainTextResponse(path.read_text())
'''

CORS_DIFF = """--- a/main.py
+++ b/main.py
@@ -9,5 +9,5 @@
 app.add_middleware(
     CORSMiddleware,
-    allow_origins=["*"],
+    allow_origins=["http://localhost:3000"],
     allow_credentials=True,
     allow_methods=["*"],
"""

BROKEN_HANDLER_DIFF = """--- a/main.py
+++ b/main.py
@@ -41,3 +41,4 @@
 def read_file(filename: str):
     path = BASE_DIR / filename
+    if not path.resolve().is_relative_to(BASE_DIR.resolve()
     if not path.exists():
"""

GOOD_HANDLER_DIFF = """--- a/main.py
+++ b/main.py
@@ -41,3 +41,5 @@
 def read_file(filename: str):
-    path = BASE_DIR / filename
+    path = (BASE_DIR / filename).resolve()
+    if not path.is_relative_to(BASE_DIR.resolve()):
+        raise HTTPException(status_code=404, detail="not found")
     if not path.exists():
"""

IMPORT_PLUS_HANDLER_DIFF = """--- a/main.py
+++ b/main.py
@@ -1,2 +1,3 @@
 from pathlib import Path
+import os

@@ -41,3 +42,5 @@
 def read_file(filename: str):
-    path = BASE_DIR / filename
+    path = (BASE_DIR / filename).resolve()
+    if not str(path).startswith(os.fspath(BASE_DIR.resolve())):
+        raise HTTPException(status_code=404, detail="not found")
     if not path.exists():
"""


class ScriptedProvider:
    """Non-offline provider returning queued proposals; records each request."""

    configured_offline = False
    descriptor = ModelDescriptor(provider="ollama", model_id="tiny-local")

    def __init__(self, diffs: list[str], path: str = "main.py"):
        self._diffs = list(diffs)
        self._path = path
        self.requests = []

    async def complete(self, *, request):
        self.requests.append(request)
        diff = self._diffs.pop(0) if self._diffs else ""
        proposal = FixerProposal(
            root_cause="model root cause", rationale="model rationale",
            files=[FileDiff(path=self._path, diff=diff)] if diff else [],
        )
        return LLMResponse(parsed=proposal, descriptor=self.descriptor)


def _finding(category: str, route: str, evidence_ids: list[str] | None = None, rule: str = "R") -> EvaluatedFinding:
    return EvaluatedFinding(
        scan_id="s", project_id="p", title=f"{category} at {route}", category=category, cwe=["CWE-22"],
        route_template=route, method="GET", description="confirmed", impact="i", runtime_confirmed=True,
        oracle_rule_id=rule, evidence_ids=evidence_ids or [],
        reproduction_summary="Reproduced on http://x: response contained application source",
        cvss=CvssResult(inputs=CvssInputs(), vector_string="CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:N/A:N",
                        base_score=7.5, severity=SeverityBand.HIGH),
        confidence=ConfidenceResult(
            inputs=ConfidenceInputs(runtime_confirmed=True, oracle_fired=True, reproduced_n_times=1,
                                    evidence_complete=True),
            band=ConfidenceLevel.HIGH, score=1.0),
        status=EvaluationStatus.CONFIRMED,
    )


def _route(path: str, handler: str, lines: tuple[int, int]) -> RouteItem:
    return RouteItem(route_template=path, method="GET", handler_name=handler, source_file="main.py",
                     source_line_range=lines)


def _context() -> AgentContext:
    return AgentContext(project_id="p", scan_id="s", routes=[
        _route("/health", "health", (21, 22)),
        _route("/files/{filename}", "read_file", (41, 45)),
    ])


def _workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "mod"
    ws.mkdir()
    (ws / "main.py").write_text(APP_SRC, encoding="utf-8")
    return ws


def test_app_line_numbers_match_the_route_table():
    lines = APP_SRC.splitlines()
    assert lines[40].startswith("def read_file")
    assert lines[20].startswith("def health")


@pytest.mark.asyncio
async def test_prompt_contains_handler_oracle_evidence_and_hint(tmp_path):
    ws = _workspace(tmp_path)
    repo = TestCaseRepository()
    tc = TestCaseRecord(
        scan_id="s", category="PATH_TRAVERSAL", route_template="/files/{filename}", method="GET",
        request={"method": "GET", "url_path": "/files/..%2fapp/main.py", "headers": {}},
        response={"status": 200, "body": "from fastapi import FastAPI"},
        oracle_result={"fired": True, "rule_id": "PATH_TRAVERSAL_FILE_LEAK"},
    )
    await repo.save(tc)
    provider = ScriptedProvider([GOOD_HANDLER_DIFF])
    fixer = FixerAgent(provider=provider, patch_repo=PatchRepository(), test_case_repo=repo)
    rec = await fixer.fix_finding(
        finding=_finding("PATH_TRAVERSAL", "/files/{filename}", [tc.id], rule="PATH_TRAVERSAL_FILE_LEAK"),
        context=_context(), project_id="p", scan_id="s", modified_workspace_root=ws,
    )
    prompt = provider.requests[0].messages[0].content
    assert provider.requests[0].prompt_version == "v2"
    assert "VULNERABLE LOCATION: route handler read_file" in prompt
    assert "path = BASE_DIR / filename" in prompt
    assert "PATH_TRAVERSAL_FILE_LEAK" in prompt
    assert "/files/..%2fapp/main.py" in prompt and "from fastapi import FastAPI" in prompt
    assert "is_relative_to" in prompt  # category hint
    assert "<<UNTRUSTED:" in prompt
    assert rec.applied is True and rec.validation.on_target is True
    assert len(provider.requests) == 1
    assert "is_relative_to" in (ws / "main.py").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_misconfig_prompt_includes_cors_setup_code(tmp_path):
    ws = _workspace(tmp_path)
    provider = ScriptedProvider([CORS_DIFF])
    fixer = FixerAgent(provider=provider, patch_repo=PatchRepository())
    rec = await fixer.fix_finding(
        finding=_finding("SECURITY_MISCONFIG", "/health"), context=_context(),
        project_id="p", scan_id="s", modified_workspace_root=ws,
    )
    prompt = provider.requests[0].messages[0].content
    assert "VULNERABLE LOCATION: CORSMiddleware configuration" in prompt
    assert "allow_credentials=True" in prompt
    # For a CORS misconfiguration, editing the CORS block IS on target.
    assert rec.applied is True, rec.apply_error


@pytest.mark.asyncio
async def test_off_target_patch_rejected_before_apply_after_one_repair_round(tmp_path):
    ws = _workspace(tmp_path)
    provider = ScriptedProvider([CORS_DIFF, CORS_DIFF])
    fixer = FixerAgent(provider=provider, patch_repo=PatchRepository())
    rec = await fixer.fix_finding(
        finding=_finding("PATH_TRAVERSAL", "/files/{filename}"), context=_context(),
        project_id="p", scan_id="s", modified_workspace_root=ws,
    )
    assert rec.applied is False
    assert rec.apply_error.startswith("patch_off_target")
    assert rec.no_patch_reason == rec.apply_error
    assert rec.validation.on_target is False
    assert len(provider.requests) == 2, "exactly one repair round"
    assert provider.requests[1].prompt_id == "fixer.repair_patch"
    repair_prompt = provider.requests[1].messages[0].content
    assert "patch_off_target" in repair_prompt and "def read_file" in repair_prompt
    assert [a["kind"] for a in rec.attempts] == ["initial", "repair"]
    assert (ws / "main.py").read_text(encoding="utf-8") == APP_SRC, "nothing written"


@pytest.mark.asyncio
async def test_syntax_error_is_repaired_in_one_round(tmp_path):
    ws = _workspace(tmp_path)
    provider = ScriptedProvider([BROKEN_HANDLER_DIFF, GOOD_HANDLER_DIFF])
    fixer = FixerAgent(provider=provider, patch_repo=PatchRepository())
    rec = await fixer.fix_finding(
        finding=_finding("PATH_TRAVERSAL", "/files/{filename}"), context=_context(),
        project_id="p", scan_id="s", modified_workspace_root=ws,
    )
    assert rec.applied is True, rec.apply_error
    assert rec.attempts[0]["error"].startswith("unparseable_patch_syntax_error")
    assert rec.attempts[1]["error"] is None
    assert "unparseable_patch_syntax_error" in provider.requests[1].messages[0].content


@pytest.mark.asyncio
async def test_repair_failure_gives_up_with_clear_reason(tmp_path):
    ws = _workspace(tmp_path)
    provider = ScriptedProvider([BROKEN_HANDLER_DIFF, BROKEN_HANDLER_DIFF, GOOD_HANDLER_DIFF])
    fixer = FixerAgent(provider=provider, patch_repo=PatchRepository())
    rec = await fixer.fix_finding(
        finding=_finding("PATH_TRAVERSAL", "/files/{filename}"), context=_context(),
        project_id="p", scan_id="s", modified_workspace_root=ws,
    )
    assert rec.applied is False
    assert len(provider.requests) == 2
    assert rec.apply_error.startswith("unparseable_patch_syntax_error: repair round also failed")


@pytest.mark.asyncio
async def test_import_only_hunk_is_allowed_alongside_handler_fix(tmp_path):
    ws = _workspace(tmp_path)
    provider = ScriptedProvider([IMPORT_PLUS_HANDLER_DIFF])
    fixer = FixerAgent(provider=provider, patch_repo=PatchRepository())
    rec = await fixer.fix_finding(
        finding=_finding("PATH_TRAVERSAL", "/files/{filename}"), context=_context(),
        project_id="p", scan_id="s", modified_workspace_root=ws,
    )
    assert rec.applied is True, rec.apply_error


FIXTURES_DIR = Path(__file__).parent / "fixtures"
VULN_FIXTURE = FIXTURES_DIR / "vulnerable_fastapi_app"

# Valid, on-target, irrelevant: adds a comment inside the vulnerable handler.
IRRELEVANT_DEBUG_DIFF = """--- a/main.py
+++ b/main.py
@@ -199,2 +199,3 @@
 def get_debug_config() -> dict[str, Any]:
+    # reviewed
     # VULNERABILITY: Unauthenticated route exposes internal environment & secrets
"""

ADMIN_KEY_ELSEWHERE_DIFF = """--- a/main.py
+++ b/main.py
@@ -105,3 +105,4 @@
 @app.get("/health")
 def health() -> dict[str, str]:
+    # require admin key here
"""


@pytest.mark.asyncio
async def test_off_target_patch_on_demo_fixture_is_rejected(tmp_path):
    from app.isolation.workspace import WorkspaceManager

    ws_manager = WorkspaceManager(workspace_root=str(tmp_path / "workspaces"))
    pid = str(uuid.uuid4())
    ws_manager.create_scan_workspace(pid, str(VULN_FIXTURE))
    mod_ws = ws_manager.create_modified_workspace(pid)
    ctx = AgentContext(project_id=pid, scan_id="s", routes=[
        _route("/health", "health", (106, 107)),
        _route("/debug/config", "get_debug_config", (199, 207)),
    ])
    provider = ScriptedProvider([ADMIN_KEY_ELSEWHERE_DIFF, ADMIN_KEY_ELSEWHERE_DIFF])
    rec = await FixerAgent(provider=provider, patch_repo=PatchRepository()).fix_finding(
        finding=_finding("BOLA", "/debug/config"), context=ctx, project_id=pid, scan_id="s",
        modified_workspace_root=mod_ws,
    )
    assert rec.applied is False and rec.apply_error.startswith("patch_off_target")


@pytest.mark.asyncio
async def test_applied_irrelevant_patch_ends_unresolved_not_fixed(tmp_path):
    """The Verifier, not the Fixer, decides: a valid on-target no-op stays unresolved."""
    from app.agents.evaluator.repository import FindingRepository
    from app.agents.verifier.schemas import VerificationOutcome
    from app.agents.verifier.verifier import VerifierAgent
    from app.database.models import ProjectRecord
    from app.isolation.workspace import WorkspaceManager

    pid = str(uuid.uuid4())
    ws_manager = WorkspaceManager(workspace_root=str(tmp_path / "workspaces"))
    ws_manager.create_scan_workspace(pid, str(VULN_FIXTURE))
    mod_ws = ws_manager.create_modified_workspace(pid)
    ctx = AgentContext(project_id=pid, scan_id="s", routes=[
        _route("/debug/config", "get_debug_config", (199, 207)),
    ])
    finding = await FindingRepository().create(_finding("SECURITY_MISCONFIG", "/debug/config",
                                                        rule="ORACLE_MISCONFIG_001"))
    provider = ScriptedProvider([IRRELEVANT_DEBUG_DIFF])
    patch = await FixerAgent(provider=provider, patch_repo=PatchRepository()).fix_finding(
        finding=finding, context=ctx, project_id=pid, scan_id="s", modified_workspace_root=mod_ws,
    )
    assert patch.applied is True, patch.apply_error

    project = ProjectRecord(id=pid, name="vulnerable fixture", source_path=str(VULN_FIXTURE),
                            entry_point="main.py", dependency_file="requirements.txt", origin="demo_fixture")
    ver = await VerifierAgent(workspace_manager=ws_manager).verify_finding(
        finding=finding, patch=patch, scan_id="s", modified_workspace=mod_ws, project=project,
    )
    assert ver.outcome == VerificationOutcome.UNRESOLVED
    assert "exploit_still_succeeded" in ver.outcome_reason
    shutil.rmtree(tmp_path / "workspaces", ignore_errors=True)
