"""
Tests for Issue 5: General Docker build fixes for GitHub-imported FastAPI projects.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from app.isolation.docker_manager import _BUILD_LOG_TAIL_LINES, DockerManager


def _mgr() -> DockerManager:
    return DockerManager(client=MagicMock())


def test_build_log_tail_is_30_lines():
    assert _BUILD_LOG_TAIL_LINES == 30


def test_windows_only_packages_stripped_from_requirements(tmp_path: Path):
    """Windows-only packages from `pip freeze` are stripped in the workspace copy."""
    req = tmp_path / "requirements.txt"
    req.write_text("fastapi==0.115.0\npywin32==306\nuvicorn==0.30.0\nwincertstore==0.2\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")

    _mgr()._write_dockerfile(tmp_path, "main.py", "requirements.txt")
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    sanitized = (tmp_path / "requirements.clairsec.txt").read_text(encoding="utf-8")
    assert "pywin32" not in sanitized
    assert "wincertstore" not in sanitized
    assert "fastapi==0.115.0" in sanitized
    assert "requirements.clairsec.txt" in df


def test_pyproject_only_project_extracts_dependencies(tmp_path: Path):
    """PEP 621 and Poetry pyproject.toml projects extract dependencies cleanly."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\ndependencies = ["fastapi>=0.100", "uvicorn"]\n',
        encoding="utf-8",
    )
    (tmp_path / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")

    _mgr()._write_dockerfile(tmp_path, "main.py", "pyproject.toml")
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "requirements.clairsec.txt" in df
    reqs = (tmp_path / "requirements.clairsec.txt").read_text(encoding="utf-8")
    assert "fastapi>=0.100" in reqs


def test_c_extension_packages_install_gcc_and_libpq(tmp_path: Path):
    """Packages like psycopg2 trigger gcc/libpq-dev installation in Dockerfile."""
    (tmp_path / "requirements.txt").write_text("fastapi\npsycopg2==2.9.9\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")

    _mgr()._write_dockerfile(tmp_path, "main.py", "requirements.txt")
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "gcc" in df
    assert "libpq-dev" in df


def test_custom_fastapi_attr_and_nested_subfolder_pythonpath(tmp_path: Path):
    """Custom FastAPI variable name and nested subfolder PYTHONPATH are handled."""
    sub = tmp_path / "backend" / "app"
    sub.mkdir(parents=True)
    (sub / "server.py").write_text("from fastapi import FastAPI\napplication = FastAPI()\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("fastapi\nuvicorn\n", encoding="utf-8")

    _mgr()._write_dockerfile(tmp_path, "backend/app/server.py", "requirements.txt")
    df = (tmp_path / "Dockerfile").read_text(encoding="utf-8")
    assert "server:application" in df
    assert "--app-dir backend/app" in df
    assert "/tmp/app/backend" in df
