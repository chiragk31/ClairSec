"""
Audit defect 6: Dockerfile generation from untrusted repository paths and manifests.

- entry-point / dependency paths are embedded in the Dockerfile and an `sh -c` CMD, so
  anything outside ^[A-Za-z0-9_./-]+$ must be rejected before any text is generated
- requirements includes inside subdirectories must resolve relative to the including file
- poetry caret/tilde specs must become valid pip syntax
- system packages are chosen from parsed package names, not blob substrings
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.isolation.docker_manager import (
    DockerManager,
    _extract_pyproject_requirements,
    _poetry_constraint_to_pip,
    _sanitize_requirements_txt,
)
from app.isolation.errors import IsolationError
from app.services.fastapi_validator import validate_fastapi_project


def _mgr() -> DockerManager:
    return DockerManager(client=MagicMock())


def _app(tmp_path: Path, entry: str = "main.py") -> None:
    p = tmp_path / entry
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")


# --------------------------------------------------------------------------- paths

@pytest.mark.parametrize(
    "entry",
    [
        "app main.py",
        "app/main.py; rm -rf /",
        "app/$(id).py",
        "app/`id`.py",
        'app/"x".py',
        "app/it's.py",
        "app/ma\nin.py",
        "../escape.py",
        "-evil.py",
    ],
)
def test_unsafe_entry_point_is_rejected(tmp_path: Path, entry: str):
    _app(tmp_path)
    (tmp_path / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
    with pytest.raises(IsolationError, match="(?i)unsafe|not allowed|invalid"):
        _mgr()._write_dockerfile(tmp_path, entry, "requirements.txt")
    assert not (tmp_path / "Dockerfile").exists()


@pytest.mark.parametrize("dep", ["req uirements.txt", "reqs/$(id).txt", "r;x.txt", "r`x`.txt"])
def test_unsafe_dependency_path_is_rejected(tmp_path: Path, dep: str):
    _app(tmp_path)
    with pytest.raises(IsolationError, match="(?i)unsafe|not allowed|invalid"):
        _mgr()._write_dockerfile(tmp_path, "main.py", dep)
    assert not (tmp_path / "Dockerfile").exists()


def test_safe_nested_paths_still_work(tmp_path: Path):
    _app(tmp_path, "backend/app/server.py")
    (tmp_path / "backend").mkdir(exist_ok=True)
    (tmp_path / "backend" / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
    _mgr()._write_dockerfile(tmp_path, "backend/app/server.py", "backend/requirements.txt")
    assert (tmp_path / "Dockerfile").is_file()


def test_validator_flags_unsafe_entry_point_at_import(tmp_path: Path):
    bad = tmp_path / "my app"
    bad.mkdir()
    (tmp_path / "my app" / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
    result = validate_fastapi_project(str(tmp_path))
    assert result.is_valid is False
    assert any("unsafe" in e.lower() or "not allowed" in e.lower() for e in result.errors)


# ---------------------------------------------------------------- requirements -r

def test_sanitize_inlines_includes_relative_to_the_including_file(tmp_path: Path):
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "base.txt").write_text("fastapi\nuvicorn\npywin32\n", encoding="utf-8")
    (tmp_path / "backend" / "requirements.txt").write_text("-r base.txt\nhttpx\n", encoding="utf-8")
    out = _sanitize_requirements_txt(tmp_path, "backend/requirements.txt")
    assert out is not None
    text = (tmp_path / out).read_text(encoding="utf-8")
    assert "-r " not in text, "include must be inlined, the output lives at the workspace root"
    assert "fastapi" in text and "uvicorn" in text and "httpx" in text
    assert "pywin32" not in text.lower()


def test_sanitize_refuses_includes_that_escape_the_workspace(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (tmp_path / "secret.txt").write_text("leaked-package\n", encoding="utf-8")
    (ws / "requirements.txt").write_text("-r ../secret.txt\npywin32\n", encoding="utf-8")
    out = _sanitize_requirements_txt(ws, "requirements.txt")
    text = (ws / out).read_text(encoding="utf-8") if out else ""
    assert "leaked-package" not in text


def test_sanitize_include_cycle_terminates(tmp_path: Path):
    (tmp_path / "a.txt").write_text("-r b.txt\npywin32\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("-r a.txt\nfastapi\n", encoding="utf-8")
    out = _sanitize_requirements_txt(tmp_path, "a.txt")
    assert out and "fastapi" in (tmp_path / out).read_text(encoding="utf-8")


# ----------------------------------------------------------------------- poetry

@pytest.mark.parametrize(
    "spec,expected",
    [
        ("^1.2", ">=1.2,<2.0"),
        ("^1.2.3", ">=1.2.3,<2.0.0"),
        ("^0.2.3", ">=0.2.3,<0.3.0"),
        ("^0.0.3", ">=0.0.3,<0.0.4"),
        ("^1", ">=1,<2"),
        ("~1.2", ">=1.2,<1.3"),
        ("~1.2.3", ">=1.2.3,<1.3.0"),
        ("~1", ">=1,<2"),
        ("~=1.2", "~=1.2"),
        ("==1.2.3", "==1.2.3"),
        ("==1.2.*", "==1.2.*"),
        ("1.2.*", "==1.2.*"),
        ("1.2.3", "==1.2.3"),
        (">=1.0,<2.0", ">=1.0,<2.0"),
        (">=1.0, <2.0", ">=1.0,<2.0"),
        ("*", ""),
    ],
)
def test_poetry_constraint_conversion(spec: str, expected: str):
    assert _poetry_constraint_to_pip(spec) == expected


def test_pyproject_poetry_specs_become_valid_pip_lines(tmp_path: Path):
    (tmp_path / "pyproject.toml").write_text(
        "[tool.poetry.dependencies]\n"
        'python = "^3.11"\n'
        'fastapi = "^0.110"\n'
        'sqlalchemy = "~1.4"\n'
        'httpx = {version = "^0.27", extras = ["http2"]}\n'
        'anyio = "*"\n',
        encoding="utf-8",
    )
    out = _extract_pyproject_requirements(tmp_path, "pyproject.toml")
    lines = (tmp_path / out).read_text(encoding="utf-8").splitlines()
    assert "fastapi>=0.110,<0.111" in lines
    assert "sqlalchemy>=1.4,<1.5" in lines
    assert "httpx[http2]>=0.27,<0.28" in lines
    assert "anyio" in lines
    assert not any("python" in ln for ln in lines)
    assert not any(ln.startswith(("sqlalchemy~1", "fastapi^")) for ln in lines)


# -------------------------------------------------------------------- sys deps

def _df(tmp_path: Path, reqs: str) -> str:
    _app(tmp_path)
    (tmp_path / "requirements.txt").write_text(reqs, encoding="utf-8")
    _mgr()._write_dockerfile(tmp_path, "main.py", "requirements.txt")
    return (tmp_path / "Dockerfile").read_text(encoding="utf-8")


def test_psycopg2_needs_libpq_and_gcc(tmp_path: Path):
    df = _df(tmp_path, "fastapi\npsycopg2==2.9.9\n")
    assert "libpq-dev" in df and "gcc" in df


def test_psycopg2_binary_does_not_install_build_toolchain(tmp_path: Path):
    df = _df(tmp_path, "fastapi\npsycopg2-binary==2.9.9\n")
    assert "gcc" not in df and "libpq-dev" not in df


def test_sys_deps_ignore_comments_and_lookalike_names(tmp_path: Path):
    df = _df(tmp_path, "fastapi\n# psycopg2 is not used\nmy-greenlet-helper\n")
    assert "gcc" not in df
