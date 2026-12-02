from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

from obfuscator import dependencies

if TYPE_CHECKING:
    import pytest

__all__: list[str] = []

ROOT: Path = Path(__file__).resolve().parents[3]


def test_dependency_list_covers_project_runtime_requirements() -> None:
    with (ROOT / "pyproject.toml").open("rb") as file:
        project = tomllib.load(file)
    requirements: list[str] = project["project"]["dependencies"]
    names = {re.split(r"[<>=!~;\[ ]", requirement, maxsplit=1)[0] for requirement in requirements}
    assert set(dependencies._DEPENDENCIES) == names | {"python-minifier", "sqlglot", "mypy"}


def test_release_installs_obfuscator_build_dependencies() -> None:
    with (ROOT / "pyproject.toml").open("rb") as file:
        project = tomllib.load(file)
    requirements: list[str] = project["dependency-groups"]["release"]
    names = {re.split(r"[<>=!~;\[ ]", requirement, maxsplit=1)[0] for requirement in requirements}
    assert {"python-minifier", "sqlglot", "mypy"} <= names


def test_dependency_check_does_not_import_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "obfuscator_dependency_fixture"
    package.mkdir()
    marker = tmp_path / "imported"
    (package / "__init__.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    monkeypatch.setattr(
        dependencies, "_DEPENDENCIES", {"fixture": package.name, "missing": "obfuscator_missing_fixture"}
    )
    assert dependencies.missing_dependencies() == ["missing (obfuscator_missing_fixture)"]
    assert package.name not in sys.modules
    assert not marker.exists()


def test_cli_reports_missing_dependencies_before_loading_pipeline(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-S", "-m", "src.obfuscator", str(tmp_path / "absent"), str(tmp_path / "output")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "missing required dependencies:" in result.stderr
    assert "discord.py (discord)" in result.stderr
    assert "python-minifier (python_minifier)" in result.stderr
    assert "mypy (mypy)" in result.stderr
    assert "uv sync --locked" in result.stderr
    assert "Traceback" not in result.stderr
    assert "No application Python modules found" not in result.stderr
    assert not (tmp_path / "output").exists()


def test_cli_help_does_not_require_dependencies() -> None:
    result = subprocess.run(
        [sys.executable, "-S", "-m", "src.obfuscator", "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "Flatten src/" in result.stdout
