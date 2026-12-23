import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("release_workflow.py")
SPEC = importlib.util.spec_from_file_location("release_workflow", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
release_workflow = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release_workflow)


def test_project_metadata_cli_reports_version(tmp_path: Path) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text(
        '[project]\nversion = "0.9.0"\nclassifiers = ["Environment :: Console"]\n',
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, str(SCRIPT), "project-metadata", "v0.9.0", str(project)],
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == "version=0.9.0\n"


@pytest.mark.parametrize(
    ("tag", "error"),
    [("v1.2.3", "does not match project version"), ("v0.9", "Invalid release tag")],
)
def test_project_metadata_rejects_invalid_or_mismatched_version(
    tmp_path: Path, tag: str, error: str
) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text('[project]\nversion = "0.9.0"\n', encoding="utf-8")
    with pytest.raises(release_workflow.WorkflowError, match=error):
        release_workflow.project_metadata(tag, project)


@pytest.mark.skipif(shutil.which("just") is None, reason="just is not installed")
def test_coverage_recipe_runs_from_a_fresh_directory(tmp_path: Path) -> None:
    justfile = SCRIPT.parent.parent / "Justfile"
    if not justfile.is_file():
        pytest.skip("Justfile is not present")
    (tmp_path / "tests").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "tests/test_temporary_directory.py").write_text(
        "def test_temporary_directory(tmp_path):\n"
        "    result = tmp_path / 'result'\n"
        "    result.write_text('passed')\n"
        "    assert result.read_text() == 'passed'\n",
        encoding="utf-8",
    )
    commands = tmp_path / "bin"
    commands.mkdir()
    uv = commands / "uv"
    uv.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "assert sys.argv[1:3] == ['run', 'pytest']\n"
        "os.execv(sys.executable, [sys.executable, '-m', *sys.argv[2:]])\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)
    environment = dict(os.environ, PATH=f"{commands}{os.pathsep}{os.environ['PATH']}")
    environment.pop("PYTEST_ADDOPTS", None)
    completed = subprocess.run(
        ["just", "--justfile", str(justfile), "--working-directory", str(tmp_path), "coverage"],
        cwd=tmp_path,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "1 passed" in completed.stdout
    assert (tmp_path / "coverage.xml").is_file()
    results = list((tmp_path / ".cache/pytest").glob("*/result"))
    assert results
    assert all(path.read_text(encoding="utf-8") == "passed" for path in results)


@pytest.mark.skipif(shutil.which("just") is None, reason="just is not installed")
def test_check_dist_uses_working_directory_qa_script(tmp_path: Path) -> None:
    justfile = SCRIPT.parent.parent / "Justfile"
    if not justfile.is_file():
        pytest.skip("Justfile is not present")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/qa_installed.py").write_text("", encoding="utf-8")
    invoked = tmp_path / "invoked_script.txt"
    commands = tmp_path / "bin"
    commands.mkdir()
    uv = commands / "uv"
    uv.write_text(
        f"#!{sys.executable}\n"
        "from pathlib import Path\n"
        "import sys\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['build', '--sdist']:\n"
        "    Path('dist').mkdir(exist_ok=True)\n"
        "    Path('dist/pratfall-1.2.3.tar.gz').write_text('', encoding='utf-8')\n"
        "elif args[:2] == ['build', '--wheel']:\n"
        "    Path('dist/pratfall-1.2.3-py3-none-any.whl').write_text('', encoding='utf-8')\n"
        "elif args == ['version', '--short']:\n"
        "    print('1.2.3')\n"
        "elif args[:2] == ['run', 'python']:\n"
        f"    Path({str(invoked)!r}).write_text(args[2], encoding='utf-8')\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)
    environment = dict(os.environ, PATH=f"{commands}{os.pathsep}{os.environ['PATH']}")
    completed = subprocess.run(
        [
            "just",
            "--justfile",
            str(justfile),
            "--working-directory",
            str(tmp_path),
            "check-dist",
            "deadbeef",
        ],
        cwd=tmp_path,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert invoked.read_text(encoding="utf-8") == "scripts/qa_installed.py"
