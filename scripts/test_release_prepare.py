import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("prepare_release.py")


def test_prepare_updates_only_project_version(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parent.parent
    original = (root / "pyproject.toml").read_text(encoding="utf-8")
    path = tmp_path / "pyproject.toml"
    path.write_text(original, encoding="utf-8")
    subprocess.run(
        [sys.executable, str(SCRIPT), "9.8.7"],
        cwd=tmp_path,
        check=True,
    )
    expected = "\n".join(
        'version = "9.8.7"' if line.startswith("version = ") else line
        for line in original.split("\n")
    )
    assert path.read_text(encoding="utf-8") == expected


@pytest.mark.parametrize("args", [[], ["1.2.3", "extra"]])
def test_prepare_rejects_wrong_argument_count(tmp_path: Path, args: list[str]) -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert "usage: prepare_release.py VERSION" in result.stderr


@pytest.mark.parametrize("version", ["v1.2.3", "1.2", "01.2.3", r"1.2.3\1"])
def test_prepare_rejects_invalid_version(tmp_path: Path, version: str) -> None:
    path = tmp_path / "pyproject.toml"
    original = '[project]\nversion = "1.0.0"\n'
    path.write_text(original, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), version],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert "Invalid release version" in result.stderr
    assert path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    "content",
    ['[project]\nname = "pratfall"\n', 'version = "1.0.0"\nversion = "2.0.0"\n'],
)
def test_prepare_rejects_missing_or_duplicate_version(tmp_path: Path, content: str) -> None:
    path = tmp_path / "pyproject.toml"
    path.write_text(content, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "9.8.7"],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert "Expected one project version" in result.stderr
    assert path.read_text(encoding="utf-8") == content
