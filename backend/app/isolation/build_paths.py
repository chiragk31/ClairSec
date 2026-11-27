"""
Validation of repository-controlled paths that are embedded in generated Dockerfiles.

The entry point and dependency file come from the untrusted imported repo and are written
into Dockerfile instructions and an `sh -c` CMD, so only a conservative character set is
accepted (no spaces, quotes, `$`, backticks, newlines, option-looking names or `..`).
"""
from __future__ import annotations

import re

SAFE_BUILD_PATH_RE = re.compile(r"^[A-Za-z0-9_./-]+$")


def unsafe_build_path_reason(path: str) -> str | None:
    """Return why `path` cannot be used in a generated Dockerfile, or None when it is safe."""
    if not path or not SAFE_BUILD_PATH_RE.fullmatch(path):
        return "only letters, digits, '_', '.', '/' and '-' are allowed (no spaces, quotes, $, backticks or newlines)"
    parts = path.split("/")
    if any(p == ".." for p in parts):
        return "'..' path segments are not allowed"
    if any(p.startswith("-") for p in parts):
        return "path segments must not start with '-'"
    return None
