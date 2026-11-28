"""
Fixer context and on-target validation (platform code, LLM.md §6, RULES.md §2).

The Fixer model only sees what this module selects: the handler for the
finding's route (from the Builder's AST route table), the app-setup code a
config-class finding lives in (CORSMiddleware, FastAPI(debug=...)), the
Pydantic models and dependencies the handler references, the oracle verdict,
and the reproduced request/response (redacted and bounded).

The same locations define where a patch is allowed to land. A patch whose
hunks edit code away from every vulnerable location is rejected before it is
applied ("patch_off_target"): a weak model that "fixes" CORS for a path
traversal produces a valid diff that can never be the fix, and it must not
reach the workspace. This is a pre-filter only; whether a patch fixes anything
is still decided by the Verifier replaying the exploit and running the
functional suite.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
import re
from typing import Any

from app.agents.builder.schemas import AgentContext, RouteItem
from app.agents.evaluator.schemas import EvaluatedFinding
from app.llm.redaction import redact_secrets

# Lines of slack around each vulnerable location within which hunks count as on-target.
ON_TARGET_MARGIN = 10
_EXCERPT_PAD = 3
_BODY_CAP = 1500
_EXCERPT_CAP = 6000

REMEDIATION_HINTS: dict[str, str] = {
    "PATH_TRAVERSAL": (
        "Resolve the joined path (base_dir / user_value).resolve() and reject the request (404 or 400) "
        "unless the resolved path is inside the resolved base directory (Path.is_relative_to). Do not rely "
        "on string checks for '..' alone: URL-encoded separators reach the handler decoded."
    ),
    "SECURITY_MISCONFIG": (
        "CORS: never combine allow_origins=['*'] (or a reflected origin) with allow_credentials=True; use an "
        "explicit list of trusted origins. Debug/config or secrets routes: remove the route or require an "
        "authenticated admin dependency, and never return secret values. Disable debug=True."
    ),
    "BOLA": (
        "After loading the object, compare its owner field to the authenticated principal from the existing "
        "auth dependency and return 403/404 when they differ. Keep the endpoint and its response shape."
    ),
    "BOPLA_MASS_ASSIGN": (
        "Accept only the fields a caller may write: forbid extra fields on the request model "
        "(ConfigDict(extra='forbid')) and/or copy an explicit allow-list of keys before updating the record."
    ),
    "BOPLA_DATA_EXPOSURE": (
        "Return an explicit response model / allow-list of public fields instead of the raw record."
    ),
    "BFLA": (
        "Require the existing auth dependency and check the caller's role/admin flag before executing the "
        "privileged function; return 403 otherwise."
    ),
    "BROKEN_AUTH": (
        "Require and validate credentials through the project's auth dependency on this route; reject "
        "missing or invalid tokens with 401."
    ),
    "SQL_INJECTION": (
        "Use parameterised queries (placeholders with a parameter tuple) instead of string formatting or "
        "concatenation of user input into SQL."
    ),
    "INJECTION": (
        "Pass user input as data, never as code: parameterised queries, argument lists without a shell, "
        "or strict allow-list validation."
    ),
}
_GENERIC_HINT = "Fix the root cause in the vulnerable handler without removing the endpoint."

ERROR_GUIDANCE: dict[str, str] = {
    "patch_off_target": (
        "Your diff edited code that is not the vulnerable location. Edit the handler / configuration "
        "shown under VULNERABLE LOCATION instead."
    ),
    "unparseable_patch_syntax_error": (
        "Applying your diff produced invalid Python. Check indentation and that every opened bracket closes."
    ),
    "diff_apply_error": (
        "Your diff's context or removed lines do not match the file. Copy context lines exactly from the "
        "excerpt below, including indentation."
    ),
    "hallucinated_path": "Your diff names a file that does not exist. Use exactly the file path given.",
    "path_outside_workspace": "Your diff names a path outside the project. Use exactly the file path given.",
    "file_not_found": "Your diff names a file that does not exist. Use exactly the file path given.",
    "patch_generation_failed": "No usable diff was returned. Return a FixerProposal with one file diff.",
}

# Validation failures that a second model attempt can plausibly correct.
REPAIRABLE_PREFIXES = (
    "patch_off_target",
    "unparseable_patch_syntax_error",
    "diff_apply_error",
    "hallucinated_path",
    "path_outside_workspace",
    "file_not_found",
    "symlink_detected",
    "path_containment_violation",
)


def remediation_hint(category: str) -> str:
    return REMEDIATION_HINTS.get(category.upper(), _GENERIC_HINT)


def error_guidance(error: str) -> str:
    for prefix, text in ERROR_GUIDANCE.items():
        if error.startswith(prefix):
            return text
    return "Correct the diff so it applies cleanly to the excerpt below."


def is_repairable(error: str | None) -> bool:
    return bool(error) and any(error.startswith(p) for p in REPAIRABLE_PREFIXES)


@dataclass
class EditRegion:
    file: str
    start: int  # 1-based inclusive
    end: int
    label: str


@dataclass
class FixContext:
    target_file: str | None
    route: RouteItem | None
    regions: list[EditRegion] = field(default_factory=list)

    @property
    def allowed_files(self) -> set[str]:
        return {_norm(r.file) for r in self.regions}


def _norm(path: str) -> str:
    p = (path or "").replace("\\", "/").strip().lstrip("/")
    if p.startswith(("a/", "b/")):
        p = p[2:]
    return p


def _template_regex(template: str) -> str:
    clean = template.split("?")[0].rstrip("/") or "/"
    return "^" + re.sub(r"\\\{[^}]+\\\}", r"[^/]+", re.escape(clean)) + "$"


def locate_route(finding: EvaluatedFinding, routes: list[RouteItem]) -> RouteItem | None:
    """The Builder route matching the finding's method and template (param names may differ)."""
    method = (finding.method or "").upper()
    exact = [r for r in routes if r.method.upper() == method and r.route_template == finding.route_template]
    if exact:
        return exact[0]
    shape = re.sub(r"\{[^}]+\}", "{}", (finding.route_template or "").rstrip("/") or "/")
    for r in routes:
        if r.method.upper() == method and re.sub(r"\{[^}]+\}", "{}", r.route_template.rstrip("/") or "/") == shape:
            return r
    # Finding recorded an instantiated path: match it against templates.
    for r in routes:
        if r.method.upper() == method and re.fullmatch(_template_regex(r.route_template), finding.route_template or ""):
            return r
    return None


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _config_regions(tree: ast.AST, file: str) -> list[EditRegion]:
    """CORSMiddleware registration and FastAPI(...) construction (debug flag)."""
    regions: list[EditRegion] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node.func)
        end = getattr(node, "end_lineno", node.lineno)
        if name == "add_middleware" and node.args and _call_name(node.args[0]) == "CORSMiddleware":
            regions.append(EditRegion(file, node.lineno, end, "CORSMiddleware configuration"))
        elif name == "FastAPI":
            regions.append(EditRegion(file, node.lineno, end, "FastAPI application setup"))
    return regions


def _handler_node(tree: ast.AST, route: RouteItem) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    start = route.source_line_range[0] if route.source_line_range else 0
    best = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == route.handler_name:
            if best is None or abs(node.lineno - start) < abs(best.lineno - start):
                best = node
    return best


def _referenced_regions(tree: ast.AST, handler: ast.AST, file: str) -> list[EditRegion]:
    """Classes used in parameter annotations and functions passed to Depends()."""
    names: set[str] = set()
    args = handler.args  # type: ignore[attr-defined]
    for a in list(args.args) + list(args.kwonlyargs):
        if a.annotation is not None:
            names |= {n.id for n in ast.walk(a.annotation) if isinstance(n, ast.Name)}
    for d in list(args.defaults) + [d for d in args.kw_defaults if d is not None]:
        if isinstance(d, ast.Call) and _call_name(d.func) == "Depends" and d.args:
            names.add(_call_name(d.args[0]))
    regions: list[EditRegion] = []
    for node in getattr(tree, "body", []):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            first = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
            label = "request model" if isinstance(node, ast.ClassDef) else "dependency"
            regions.append(EditRegion(file, first, getattr(node, "end_lineno", node.lineno), f"{label} {node.name}"))
    return regions


def build_fix_context(finding: EvaluatedFinding, context: AgentContext, source_by_file: dict[str, str]) -> FixContext:
    """
    Select the vulnerable locations for this finding from the Builder route table
    (or finding.source_locations) plus category-specific setup code.
    """
    route = locate_route(finding, context.routes)
    regions: list[EditRegion] = []
    target_file: str | None = None

    if route is not None and route.source_file:
        target_file = route.source_file
        start, end = route.source_line_range if route.source_line_range else (1, 1)
        source = source_by_file.get(_norm(target_file), "")
        tree = None
        try:
            tree = ast.parse(source) if source else None
        except SyntaxError:
            tree = None
        handler = _handler_node(tree, route) if tree is not None else None
        if handler is not None:
            first = min([handler.lineno] + [d.lineno for d in handler.decorator_list])
            start, end = first, getattr(handler, "end_lineno", end) or end
        regions.append(EditRegion(target_file, start, end, f"route handler {route.handler_name}"))
        if tree is not None and handler is not None:
            regions.extend(_referenced_regions(tree, handler, target_file))
    elif finding.source_locations:
        loc = finding.source_locations[0]
        target_file = loc.get("file") or loc.get("path")
        if target_file:
            ls = int(loc.get("line_start") or loc.get("lineStart") or 1)
            le = int(loc.get("line_end") or loc.get("lineEnd") or ls)
            regions.append(EditRegion(target_file, ls, le, "recorded source location"))

    if finding.category.upper() == "SECURITY_MISCONFIG":
        for fname, src in source_by_file.items():
            try:
                tree = ast.parse(src)
            except SyntaxError:
                continue
            cfg = _config_regions(tree, fname)
            regions.extend(cfg)
            if cfg and target_file is None:
                target_file = fname

    return FixContext(target_file=target_file, route=route, regions=regions)


def render_excerpts(ctx: FixContext, source_by_file: dict[str, str]) -> str:
    """Vulnerable-location excerpts, each with its real line range."""
    parts: list[str] = []
    total = 0
    for r in ctx.regions:
        lines = source_by_file.get(_norm(r.file), "").splitlines()
        if not lines:
            continue
        lo = max(1, r.start - _EXCERPT_PAD)
        hi = min(len(lines), r.end + _EXCERPT_PAD)
        body = "\n".join(lines[lo - 1:hi])
        chunk = f"--- VULNERABLE LOCATION: {r.label} ({r.file}, lines {lo}-{hi}) ---\n{body}"
        if total + len(chunk) > _EXCERPT_CAP:
            break
        parts.append(chunk)
        total += len(chunk)
    return "\n\n".join(parts) if parts else "(no vulnerable location could be located in the route table)"


def render_evidence(request: dict[str, Any] | None, response: dict[str, Any] | None) -> str:
    """Redacted, bounded reproduced exchange."""
    if not request and not response:
        return "(reproduced request/response not available)"
    req = request or {}
    res = response or {}
    hdrs = ", ".join(f"{k}: {v}" for k, v in (req.get("headers") or {}).items())
    body = req.get("body")
    lines = [
        f"REQUEST: {req.get('method', '')} {req.get('url_path', '')}",
        f"Request headers: {hdrs or '(none)'}",
    ]
    if body:
        lines.append(f"Request body: {str(body)[:_BODY_CAP]}")
    lines.append(f"RESPONSE STATUS: {res.get('status', '')}")
    lines.append(f"Response body (truncated): {str(res.get('body') or '')[:_BODY_CAP]}")
    return redact_secrets("\n".join(lines))


@dataclass
class TouchedSpan:
    start: int  # 1-based, original file coordinates
    end: int
    added: list[str]
    removed: list[str]


def _imports_only(span: TouchedSpan) -> bool:
    if span.removed:
        return False
    added = [a.strip() for a in span.added if a.strip()]
    return bool(added) and all(a.startswith(("import ", "from ")) for a in added)


def check_on_target(
    ctx: FixContext,
    file: str,
    spans: list[TouchedSpan],
    margin: int = ON_TARGET_MARGIN,
) -> str | None:
    """
    Return None when every hunk lands on a vulnerable location (± margin) or only
    adds import lines; otherwise a "patch_off_target: ..." reason. When no
    location is known the check cannot judge and returns None.
    """
    if not ctx.regions:
        return None
    nfile = _norm(file)
    if nfile not in ctx.allowed_files:
        return (
            f"patch_off_target: diff edits {nfile} but the vulnerable location is in "
            f"{', '.join(sorted(ctx.allowed_files))}"
        )
    regions = [r for r in ctx.regions if _norm(r.file) == nfile]
    for s in spans:
        if _imports_only(s):
            continue
        if not any(s.start <= r.end + margin and s.end >= r.start - margin for r in regions):
            where = "; ".join(f"{r.label} lines {r.start}-{r.end}" for r in regions)
            return (
                f"patch_off_target: hunk at lines {s.start}-{s.end} is not near the vulnerable "
                f"location ({where})"
            )
    return None
