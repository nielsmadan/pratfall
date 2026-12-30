import io
import json
import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from pratfall import local_trust
from pratfall.catalog import AGENTS


@contextmanager
def reset_inherited_sigint() -> Iterator[None]:
    if signal.getsignal(signal.SIGINT) is not signal.SIG_IGN:
        yield
        return
    signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, signal.SIG_IGN)


@pytest.fixture(scope="session", autouse=True)
def inherited_sigint() -> Iterator[None]:
    with reset_inherited_sigint():
        yield


@pytest.fixture(autouse=True)
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", os.defpath)
    for name in ("NO_COLOR", "CLICOLOR_FORCE", "TERM", "PRATFALL_RUN_LOG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.setenv("EDITOR", "/nonexistent/prat-test-editor")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state-home"))
    monkeypatch.setattr("pratfall.config.is_trusted", lambda _directory, _env: True)
    monkeypatch.chdir(tmp_path)
    stdin = io.StringIO("")
    monkeypatch.setattr(stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys, "stdin", stdin)


@pytest.fixture
def no_process_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("validation must not launch a process")

    monkeypatch.setattr(subprocess, "Popen", forbidden)


@pytest.fixture(scope="session")
def opencode_one_bin(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("opencode-bin")
    executable = directory / "opencode"
    executable.write_text("#!/bin/sh\necho 1.19.3\n")
    executable.chmod(0o755)
    return directory


@pytest.fixture(scope="session")
def agent_stubs_bin(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("agent-stubs")
    for name in {agent.command[0] for agent in AGENTS}:
        stub = directory / name
        stub.write_text("#!/bin/sh\nexit 97\n")
        stub.chmod(0o755)
    return directory


@pytest.fixture
def installed_agents(agent_stubs_bin: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", f"{os.environ['PATH']}{os.pathsep}{agent_stubs_bin}")


@pytest.fixture
def opencode_one_on_path(opencode_one_bin: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", f"{opencode_one_bin}{os.pathsep}{os.environ['PATH']}")


@pytest.fixture
def terminal_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pratfall.cli.presentation._stderr_is_tty", lambda: True)


@pytest.fixture
def real_trust(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pratfall.config.is_trusted", local_trust.is_trusted)


@pytest.fixture
def native_contract_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    script = Path(__file__).resolve().parents[1] / "scripts" / "qa_installed.py"
    config = tmp_path / "native-contract.toml"
    lines = ["version=1"]
    for agent in (
        "kimi",
        "kilo",
        "goose",
        "warp",
        "qwen",
        "amp",
        "reasonix",
        "droid",
        "vibe",
        "crush",
        "devin",
        "cortex",
        "grok",
        "pi",
    ):
        command = [sys.executable, str(script), "--fake-native", agent]
        lines.extend((f"[agents.{agent}]", f"command={json.dumps(command)}"))
    config.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("PRAT_QA_LOG", str(tmp_path / "native-calls.jsonl"))
    return config
