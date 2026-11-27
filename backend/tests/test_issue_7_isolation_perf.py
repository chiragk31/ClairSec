"""
Tests for Issue 7: Isolation performance optimizations
(skip .git/node_modules/__pycache__, Dockerfile layer caching, health-check backoff).
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from app.isolation.docker_manager import DockerManager
from app.isolation.workspace import WorkspaceManager


def test_workspace_copy_skips_git_node_modules_pycache(tmp_path: Path):
    src = tmp_path / "src_proj"
    src.mkdir()
    (src / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
    (src / ".git").mkdir()
    (src / ".git" / "config").write_text("git", encoding="utf-8")
    (src / "node_modules").mkdir()
    (src / "node_modules" / "pkg.js").write_text("js", encoding="utf-8")
    (src / "__pycache__").mkdir()
    (src / "__pycache__" / "main.cpython-311.pyc").write_bytes(b"pyc")

    ws_root = tmp_path / "ws"
    wm = WorkspaceManager(workspace_root=str(ws_root))
    dest = wm.create_scan_workspace("00000000-0000-0000-0000-000000000001", str(src))

    assert (dest / "main.py").is_file()
    assert not (dest / ".git").exists()
    assert not (dest / "node_modules").exists()
    assert not (dest / "__pycache__").exists()


def test_dockerfile_caches_pip_layer_before_source_copy(tmp_path: Path):
    (tmp_path / "requirements.txt").write_text("fastapi\nuvicorn\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")

    mgr = DockerManager(client=MagicMock())
    mgr._write_dockerfile(tmp_path, "main.py", "requirements.txt")
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")

    pip_idx = df.index("RUN pip install")
    copy_all_idx = df.index("COPY . .")
    assert pip_idx < copy_all_idx


def test_dockerfile_falls_back_to_fullcopy_on_nested_include(tmp_path: Path):
    (tmp_path / "requirements.txt").write_text("-r base.txt\nfastapi\n", encoding="utf-8")
    (tmp_path / "base.txt").write_text("uvicorn\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")

    mgr = DockerManager(client=MagicMock())
    mgr._write_dockerfile(tmp_path, "main.py", "requirements.txt")
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")

    pip_idx = df.index("RUN pip install")
    copy_all_idx = df.index("COPY . .")
    assert copy_all_idx < pip_idx
