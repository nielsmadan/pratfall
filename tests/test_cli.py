import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import FrameType

import pytest

import pratfall.cli as cli_module
from cli_helpers import CLAUDE_SUCCESS, UnreadInput, argument_limit_size, write_agent
from pratfall import __version__
from pratfall.catalog import AGENTS, BY_NAME, BY_SELECTOR
from pratfall.cli import dispatch as dispatch_module
from pratfall.cli import doctor as doctor_module
from pratfall.cli import main
from pratfall.cli import presentation as presentation_module
from pratfall.cli.doctor import (
    AgentCheck,
    ConfigCheck,
    _doctor,
    _doctor_inventory,
    _version_result,
)
from pratfall.cli.listing import agent_line
from pratfall.cli.parsing import (
    _COMMAND_EXAMPLES,
    _CONFIG_COMMAND_HELP,
    _MANAGEMENT_HELP,
    _RUN_FLAG_NAMES,
    _RUN_OPTIONS,
    _WORKFLOW_FLAGS,
    _parse_run,
    help_request,
    run_options_text,
    run_selector,
)
from pratfall.cli.presentation import Which, display_width
from pratfall.cli.shell_completion import _run_flags
from pratfall.config import init_config, load_config, resolve_profile, supports_setting
from pratfall.errors import PratError
from pratfall.interruption import InterruptionState
from pratfall.models import Config, Invocation, Options, PromptTemplate, RawCapture
from pratfall.runner import ProcessResult, RunLimits
from pratfall.runner import run as run_process


@pytest.mark.parametrize(
    "arguments",
    [["--help"], ["config", "--help"], ["list", "agents", "--help"], ["completion", "--help"]],
)
def test_help_is_available(arguments: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        main(arguments)
    assert caught.value.code == 0
    assert "usage: prat" in capsys.readouterr().out


def test_trust_help_describes_directories(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        main(["trust", "--help"])
    assert caught.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "DIR Directory to trust or revoke; default: the invocation directory." in help_text
    assert "--list List trusted directories." in help_text


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        main(["--version"])
    assert caught.value.code == 0
    assert capsys.readouterr().out == f"prat {__version__}\n"


def test_no_arguments_at_a_terminal_shows_help(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli_module, "_stdin_is_tty", lambda: True)
    assert main([]) == 0
    assert capsys.readouterr().out.startswith("usage: prat [-h]")


@pytest.mark.parametrize(
    "arguments", [[], ["--config", "missing.toml"], ["--dry-run"], ["--progress"], ["-f", "x"]]
)
def test_missing_selector_is_an_error_without_reading_stdin(
    arguments: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    assert main(arguments) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "prat: a selector is required; run 'prat --help'\n"


def test_missing_selector_with_json_is_one_error_object(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli_module, "_stdin_is_tty", lambda: True)
    assert main(["--json"]) == 2
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "status": "error",
        "exit_code": 2,
        "error": {
            "code": "invalid_arguments",
            "message": "a selector is required; run 'prat --help'",
        },
    }


@pytest.mark.parametrize("arguments", [["--version", "--json"], ["--json", "--version"]])
def test_version_with_json_prints_the_version_object(
    arguments: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(arguments) == 0
    assert json.loads(capsys.readouterr().out) == {"schema_version": 1, "version": __version__}


@pytest.mark.parametrize("flag", ["--trace", "-x", "--extract"])
def test_run_flag_without_selector_uses_normalized_run_error(
    capsys: pytest.CaptureFixture[str],
    flag: str,
) -> None:
    assert main([flag, "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["agent"] is None
    assert result["error"] == {
        "code": "invalid_arguments",
        "message": "a selector is required; run 'prat --help'",
    }


def test_top_level_help_exposes_run_contract(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        main(["--help"])
    assert caught.value.code == 0
    output = capsys.readouterr().out
    assert "prat [RUN_OPTIONS] SELECTOR [PROMPT | VALUE...] [-- NATIVE_ARGS]" in output
    assert "  --param NAME=VALUE        Fill a prompt parameter; repeat for several." in output
    assert (
        "  --timeout SECONDS         Set the wall-clock deadline in seconds, or none "
        "(0 also turns it off).\n"
    ) in output
    assert (
        "  --dry-run                 Preview the resolved invocation without launching the agent.\n"
    ) in output
    for flag in (
        "--prompt TEXT",
        "-f, --file PATH",
        "--model MODEL",
        "--effort EFFORT",
        "--fast / --no-fast",
        "--timeout SECONDS",
        "--cwd PATH",
        "--trace",
        "--notify / --no-notify",
        "-x, --extract",
        "--dry-run",
    ):
        assert flag in output
    assert 'prat simple "review this change" --effort low' in output
    assert "prat cc -" in output
    assert "prat cc --file prompt.md" in output
    assert "prat cc --prompt=-leading-dash" in output


def test_agents_inventory_reports_aliases_and_capabilities(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["list", "agents", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["schema_version"] == 1
    assert [agent["name"] for agent in result["agents"]] == [agent.name for agent in AGENTS]
    kiro = next(agent for agent in result["agents"] if agent["name"] == "kiro")
    assert kiro["aliases"] == []
    assert kiro["capabilities"]["model"] is True
    assert kiro["capabilities"]["effort_values"] == ["low", "medium", "high", "xhigh", "max"]
    hermes = next(agent for agent in result["agents"] if agent["name"] == "hermes")
    assert hermes["capabilities"]["effort_values"] == [
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
        "ultra",
    ]
    assert (
        next(agent for agent in result["agents"] if agent["name"] == "claude")["capabilities"][
            "fast"
        ]
        is True
    )
    assert kiro["capabilities"]["fast"] is False


@pytest.mark.parametrize(
    ("selector", "header"),
    [
        (
            "cc",
            (
                "claude (cc): model, provider, effort, fast, add_dirs, instructions, schema, "
                "session_id, max_budget_usd, max_turns"
            ),
        ),
        ("kiro", f"kiro: model, effort, argument_prompt_limit={argument_limit_size('Kiro')}"),
        ("warp", f"warp: model, argument_prompt_limit={argument_limit_size('Warp')}"),
        ("qwen", "qwen: model, add_dirs, instructions, schema, max_turns"),
        ("amp", "amp: fast"),
        ("vibe", "vibe: max_budget_usd, max_turns"),
    ],
)
def test_agent_help_header_lists_supported_settings(
    selector: str, header: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["help", selector]) == 0
    assert capsys.readouterr().out.splitlines()[0] == header


def test_list_agents_shows_installed_agents_then_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("claude", "pi"):
        executable = tmp_path / name
        executable.write_text("#!/bin/sh\n", encoding="utf-8")
        executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert main(["list", "agents"]) == 0
    others = ", ".join(agent.name for agent in AGENTS if agent.name not in {"claude", "pi"})
    assert capsys.readouterr().out == (
        f"NAME    ALIASES\nclaude  cc\npi      -\nnot installed: {others}\n"
    )
    assert main(["list", "agents", "--json"]) == 0
    records = json.loads(capsys.readouterr().out)["agents"]
    assert [record["name"] for record in records if record["installed"]] == ["claude", "pi"]


@pytest.mark.parametrize(
    "arguments",
    [
        ["--config", "chosen.toml", "config", "path"],
        ["config", "--config", "chosen.toml", "path"],
        ["config", "path", "--config", "chosen.toml"],
    ],
)
def test_config_flags_work_at_each_management_level(
    arguments: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(arguments) == 0
    assert (
        capsys.readouterr().out.splitlines()[1] == f"local   {tmp_path / 'chosen.toml'} (--config)"
    )


@pytest.mark.parametrize("arguments", [["--json", "config", "path"], ["config", "path", "--json"]])
def test_json_flag_survives_subparser_defaults(
    arguments: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(arguments) == 0
    assert json.loads(capsys.readouterr().out)["schema_version"] == 1


def test_init_and_validate_management(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "config.toml"
    assert main(["config", "init", "--config", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "path": str(path),
        "created": True,
    }
    assert main(["config", "validate", "--config", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "valid": True,
        "files": [
            {
                "scope": "global",
                "path": str(tmp_path / "config-home/pratfall/config.toml"),
                "exists": False,
                "loaded": False,
                "trusted": None,
            },
            {"scope": "local", "path": str(path), "exists": True, "loaded": True, "trusted": None},
        ],
        "problems": [],
        "notes": [],
    }
    assert main(["config", "validate", "--config", str(path)]) == 0
    assert capsys.readouterr().out == f"Valid config: {path}\n"


@pytest.mark.usefixtures("real_trust")
def test_config_init_local_creates_a_starter_pratfile_and_names_the_trust_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    local = tmp_path / ".pratfile"
    assert main(["config", "init", "--local"]) == 0
    captured = capsys.readouterr()
    assert captured.out == f"Created {local}\n"
    assert captured.err == (
        f"prat: {local}: local config is not trusted; review it, then trust its directory and "
        f"everything under it with: prat trust {tmp_path}\n"
    )
    assert local.stat().st_mode & 0o777 == 0o600
    assert local.read_text(encoding="utf-8").startswith("#")
    assert main(["config", "init", "--local"]) == 2
    assert capsys.readouterr().err == (f"prat: {local}: already exists; edit it\n")
    assert not (tmp_path / "config-home/pratfall/config.toml").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads files without read permission")
@pytest.mark.parametrize("scope", ["global", "local"])
def test_unreadable_config_names_the_os_reason_in_plain_words(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], scope: str
) -> None:
    path = (
        init_config(cwd=Path.cwd(), env=os.environ) if scope == "global" else tmp_path / ".pratfile"
    )
    path.write_text("version = 1\n", encoding="utf-8")
    path.chmod(0)
    try:
        assert main(["cc", "hi", "--dry-run"]) == 2
    finally:
        path.chmod(0o600)
    assert capsys.readouterr().err == f"prat: {path}: cannot read config: permission denied\n"


@pytest.mark.parametrize("scope", ["global", "local"])
def test_a_config_that_is_not_utf8_names_the_byte_and_its_offset(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], scope: str
) -> None:
    path = (
        init_config(cwd=Path.cwd(), env=os.environ) if scope == "global" else tmp_path / ".pratfile"
    )
    path.write_bytes(b"version = 1\n# \xff\n")
    assert main(["cc", "hi", "--dry-run"]) == 2
    assert capsys.readouterr().err == (
        f"prat: {path}: config is not valid UTF-8 (byte 0xff at offset 14)\n"
    )


@pytest.mark.parametrize(
    ("target", "problem"), [("missing", "does not exist"), ("file", "not a directory")]
)
def test_trust_tells_a_missing_path_from_a_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], target: str, problem: str
) -> None:
    (tmp_path / "file").write_text("", encoding="utf-8")
    assert main(["trust", target]) == 2
    assert capsys.readouterr().err == f"prat: {tmp_path / target}: {problem}\n"


@pytest.mark.usefixtures("real_trust")
def test_config_init_local_in_a_trusted_folder_prints_only_the_created_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main(["trust", str(tmp_path)]) == 0
    folder = tmp_path / "new"
    folder.mkdir()
    monkeypatch.chdir(folder)
    capsys.readouterr()
    assert main(["config", "init", "--local", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "schema_version": 1,
        "path": str(folder / ".pratfile"),
        "created": True,
    }
    assert captured.err == ""


def test_config_init_local_refuses_when_a_pratfile_above_applies(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    above = tmp_path / ".pratfile"
    above.write_text("version=1\n", encoding="utf-8")
    folder = tmp_path / "sub"
    folder.mkdir()
    monkeypatch.chdir(folder)
    assert main(["config", "init", "--local"]) == 2
    assert capsys.readouterr().err == (
        f"prat: --local: {above} already applies here; edit it, or run from its folder\n"
    )
    assert sorted(folder.iterdir()) == []


def test_config_init_local_refuses_in_the_home_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "me"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(home)
    assert main(["config", "init", "--local"]) == 2
    assert capsys.readouterr().err == (
        f"prat: --local: {home}: a .pratfile in your home directory applies to every "
        f"folder under it; use the global config instead: "
        f"{tmp_path / 'config-home/pratfall/config.toml'} (prat config init)\n"
    )
    assert sorted(home.iterdir()) == []


def test_config_init_local_refuses_above_the_home_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    above = tmp_path / "h"
    (above / "me").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(above / "me"))
    monkeypatch.chdir(above)
    assert main(["config", "init", "--local"]) == 2
    assert capsys.readouterr().err.startswith(
        f"prat: --local: {above}: a .pratfile in a folder above your home directory applies"
    )
    assert sorted(above.iterdir()) == [above / "me"]


def test_config_init_local_refuses_in_a_home_directory_reached_through_a_symlink(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "real-home"
    real.mkdir()
    (tmp_path / "home-link").symlink_to(real)
    monkeypatch.setenv("HOME", str(tmp_path / "home-link"))
    monkeypatch.chdir(real)
    assert main(["config", "init", "--local"]) == 2
    assert capsys.readouterr().err.startswith(
        f"prat: --local: {real}: a .pratfile in your home directory applies"
    )
    assert sorted(real.iterdir()) == []


@pytest.mark.usefixtures("real_trust")
def test_config_init_local_below_home_still_names_the_trust_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "me"
    repo = home / "code" / "repo"
    repo.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(repo)
    assert main(["config", "init", "--local"]) == 0
    captured = capsys.readouterr()
    assert captured.out == f"Created {repo / '.pratfile'}\n"
    assert captured.err.endswith(f"everything under it with: prat trust {repo}\n")


@pytest.mark.usefixtures("real_trust")
def test_untrusted_pratfile_in_home_points_to_the_global_config_until_home_is_trusted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "me"
    repo = home / "code" / "repo"
    repo.mkdir(parents=True)
    (home / ".pratfile").write_text("version=1\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(repo)
    message = (
        f"prat: {home / '.pratfile'}: local config is not trusted; a .pratfile in your home "
        f"directory applies to every folder under it; use the global config instead: "
        f"{tmp_path / 'config-home/pratfall/config.toml'}\n"
    )
    note = (
        f"local   {home / '.pratfile'} (untrusted, not loaded; a .pratfile in your home "
        f"directory applies to every folder under it; use the global config instead: "
        f"{tmp_path / 'config-home/pratfall/config.toml'})"
    )
    assert main(["list", "profiles"]) == 2
    assert capsys.readouterr().err == message
    assert main(["doctor"]) == 2
    assert note in capsys.readouterr().out.splitlines()
    assert main(["config", "path"]) == 0
    assert capsys.readouterr().out.splitlines()[1] == note
    assert main(["trust", str(home)]) == 0
    assert capsys.readouterr().out == f"Trusted {home} and everything under it\n"
    assert main(["list", "profiles"]) == 0


def test_config_init_local_below_a_home_pratfile_points_to_the_global_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "me"
    repo = home / "code" / "repo"
    repo.mkdir(parents=True)
    (home / ".pratfile").write_text("version=1\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(repo)
    assert main(["config", "init", "--local"]) == 2
    assert capsys.readouterr().err == (
        f"prat: --local: {home / '.pratfile'} already applies here; a .pratfile in your home "
        f"directory applies to every folder under it; use the global config instead: "
        f"{tmp_path / 'config-home/pratfall/config.toml'}\n"
    )
    assert sorted(repo.iterdir()) == []


def test_config_init_local_with_config_is_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["config", "init", "--local", "--config", "x.toml"]) == 2
    assert capsys.readouterr().err == "prat: --local cannot be combined with --config\n"
    assert not (tmp_path / "x.toml").exists()


@pytest.mark.usefixtures("installed_agents")
def test_prat_init_names_both_config_init_commands_and_init_stays_a_profile_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["init"]) == 2
    assert capsys.readouterr().err == (
        "prat: unknown selector 'init'; to create a config, run 'prat config init' (global) "
        "or 'prat config init --local'\n"
    )
    config = tmp_path / "config.toml"
    config.write_text('version=1\n[profiles.init]\nagent="claude"\n', encoding="utf-8")
    assert main(["init", "hi", "--dry-run", "--json", "--config", str(config)]) == 0
    assert json.loads(capsys.readouterr().out)["profile"] == "init"


@pytest.mark.usefixtures("real_trust")
def test_local_config_runs_only_after_trust(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    local = tmp_path / ".pratfile"
    write_agent(tmp_path, "claude", CLAUDE_SUCCESS).rename(local)
    assert main(["cc", "hello", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == {
        "code": "invalid_config",
        "message": (
            f"{local}: local config is not trusted; review it, then trust its directory and "
            f"everything under it with: prat trust {tmp_path}"
        ),
    }
    assert main(["trust", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "path": os.path.realpath(tmp_path),
        "trusted": True,
    }
    assert main(["cc", "hello", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "success"


@pytest.mark.usefixtures("real_trust")
def test_management_commands_refuse_untrusted_local_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".pratfile").write_text('version=1\n[profiles.work]\nagent="cx"\n')
    assert main(["list", "profiles"]) == 2
    assert "local config is not trusted" in capsys.readouterr().err
    assert main(["trust"]) == 0
    assert capsys.readouterr().out == (
        f"Trusted {os.path.realpath(tmp_path)} and everything under it\n"
    )
    assert main(["list", "profiles"]) == 0


@pytest.mark.usefixtures("real_trust")
@pytest.mark.usefixtures("installed_agents")
def test_trusted_repo_root_runs_from_subdirectories_and_ignores_cwd_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, elsewhere = tmp_path / "repo", tmp_path / "elsewhere"
    (repo / "a" / "b").mkdir(parents=True)
    elsewhere.mkdir()
    (repo / ".pratfile").write_text('version=1\n[profiles.triage]\nagent="cx"\n')
    assert main(["trust", str(repo)]) == 0
    capsys.readouterr()
    os.chdir(repo / "a" / "b")
    for extra in ([], ["--cwd", str(elsewhere)]):
        assert main(["triage", "prompt", *extra, "--dry-run", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["profile"] == "triage"


@pytest.mark.usefixtures("real_trust")
def test_untrusted_ancestor_local_config_refuses_from_a_subdirectory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / ".pratfile").write_text('version=1\n[profiles.triage]\nagent="cx"\n')
    os.chdir(tmp_path / "a" / "b")
    assert main(["triage", "prompt", "--dry-run"]) == 2
    assert capsys.readouterr().err == (
        f"prat: {tmp_path / '.pratfile'}: local config is not trusted; review it, then trust "
        f"its directory and everything under it with: prat trust {tmp_path}\n"
    )


@pytest.mark.parametrize(
    "arguments", [["trust", "--config", "team.toml"], ["--config", "team.toml", "trust", "--list"]]
)
def test_trust_rejects_config(arguments: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(arguments) == 2
    assert capsys.readouterr().err == (
        "prat: a --config file is already trusted; trust a directory with prat trust DIR\n"
    )


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (
            ["--config", "team.toml", "version"],
            "prat: version does not read config; --config is not supported\n",
        ),
        (
            ["--config", "team.toml", "completion", "bash"],
            "prat: completion does not read config; --config is not supported\n",
        ),
    ],
)
def test_version_and_completion_reject_config(
    arguments: list[str], expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(arguments) == 2
    assert capsys.readouterr().err == expected


@pytest.mark.parametrize("arguments", [["version"], ["--version"]])
def test_main_handles_oserror_on_final_stdout_flush(
    arguments: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    silenced: list[str] = []

    class FailingFlush:
        def write(self, text: str) -> int:
            return len(text)

        def flush(self) -> None:
            raise OSError("no space left on device")

    monkeypatch.setattr(sys, "stdout", FailingFlush())
    monkeypatch.setattr(presentation_module, "_silence_broken_stream", silenced.append)
    assert main(arguments) == 1
    assert silenced == ["stdout"]


def test_trust_list_shows_sorted_directories_and_marks_missing_ones(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["trust", "--list"]) == 0
    assert capsys.readouterr().out == ""
    for name in ("repo", "gone"):
        (tmp_path / name).mkdir()
        assert main(["trust", name]) == 0
    (tmp_path / "gone").rmdir()
    capsys.readouterr()
    real = os.path.realpath(tmp_path)
    assert main(["trust", "--list"]) == 0
    assert capsys.readouterr().out == f"{real}/gone (missing)\n{real}/repo\n"
    assert main(["trust", "--list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "directories": [
            {"path": f"{real}/gone", "exists": False},
            {"path": f"{real}/repo", "exists": True},
        ],
    }


@pytest.mark.parametrize(
    "arguments", [["trust", "--list", "repo"], ["trust", "--list", "--revoke"]]
)
def test_trust_list_takes_no_other_target(
    arguments: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(arguments) == 2
    assert capsys.readouterr().err == "prat: --list cannot be combined with --revoke or DIR\n"


@pytest.mark.usefixtures("real_trust")
def test_trust_revoke_through_a_parent_names_the_parent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "repo" / "a").mkdir(parents=True)
    repo = os.path.realpath(tmp_path / "repo")
    assert main(["trust", "repo"]) == 0
    capsys.readouterr()
    assert main(["trust", "--revoke", "repo/a"]) == 2
    assert capsys.readouterr().err == (
        f"prat: {repo}/a is trusted through {repo}; revoke that with prat trust --revoke {repo}\n"
    )


@pytest.mark.usefixtures("real_trust")
def test_trust_revoke_of_an_untrusted_directory_says_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["trust", "--revoke", str(tmp_path / "elsewhere")]) == 0
    assert capsys.readouterr().out == f"{os.path.realpath(tmp_path)}/elsewhere was not trusted\n"


@pytest.mark.usefixtures("real_trust")
def test_trust_revoke_of_an_untrusted_directory_as_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["trust", "--revoke", str(tmp_path / "elsewhere"), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "path": f"{os.path.realpath(tmp_path)}/elsewhere",
        "trusted": False,
    }


@pytest.mark.usefixtures("real_trust")
def test_trust_revoke_defaults_to_the_invocation_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "repo" / "a").mkdir(parents=True)
    (tmp_path / "repo" / ".pratfile").write_text('version=1\n[profiles.triage]\nagent="cx"\n')
    repo = os.path.realpath(tmp_path / "repo")
    assert main(["trust", "repo"]) == 0
    capsys.readouterr()
    os.chdir(tmp_path / "repo")
    assert main(["trust", "--revoke"]) == 0
    assert capsys.readouterr().out == f"Revoked {repo}\n"
    os.chdir(tmp_path / "repo" / "a")
    assert main(["triage", "prompt", "--dry-run"]) == 2
    assert "local config is not trusted" in capsys.readouterr().err


@pytest.mark.parametrize(("flag", "renamed"), [("--attach", "--attachment")])
def test_renamed_run_flags_reject_their_old_spellings(
    flag: str, renamed: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["pi", flag, "x", "hi", "--dry-run", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == {
        "code": "invalid_arguments",
        "message": f"unrecognized argument: {flag}; did you mean '{renamed}'?",
    }


@pytest.mark.usefixtures("installed_agents")
def test_renamed_run_flags_render_native_arguments(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "x.png").write_bytes(b"png")
    arguments = ["--attachment", "x.png", "--dry-run", "--json"]
    assert main(["pi", "hi", *arguments]) == 0
    assert json.loads(capsys.readouterr().out)["argv"][-1:] == [f"@{tmp_path / 'x.png'}"]


@pytest.mark.usefixtures("terminal_stderr", "installed_agents")
def test_notes_on_a_terminal_keep_a_plain_label(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text('version = 1\n[profiles.simple]\nagent = "codex"\n', encoding="utf-8")
    local_path = tmp_path / ".pratfile"
    local_path.write_text('version=1\n[profiles.simple]\nagent="cc"\n')
    assert main(["config", "validate"]) == 0
    note = f"{local_path}: profile 'simple' replaces the profile from {global_path}"
    assert capsys.readouterr().err == f"prat: note: {note}\n"
    global_path.write_text("version = 1\n[profiles.p]\nagnt = 'codex'\n", encoding="utf-8")
    assert main(["doctor"]) == 2
    assert capsys.readouterr().err == (
        f"prat: note: {global_path} did not load; agent commands set there are not applied\n"
    )


@pytest.mark.usefixtures("terminal_stderr", "real_trust")
def test_the_trust_hint_on_a_terminal_keeps_a_plain_label(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["config", "init", "--local"]) == 0
    hint = capsys.readouterr().err
    assert hint.startswith(f"prat: {tmp_path / '.pratfile'}")


def test_trust_moved_out_of_config(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["config", "trust"]) == 2
    assert capsys.readouterr().err == (
        "prat: unknown config command 'trust' (choose from path, init, validate)\n"
    )


def test_default_validate_explains_missing_config(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["config", "validate"]) == 0
    assert "using built-in defaults" in capsys.readouterr().out


@pytest.mark.parametrize("command", [["list", "profiles"], ["config", "validate"], ["doctor"]])
@pytest.mark.usefixtures("installed_agents")
def test_management_merges_configs_and_notes_replacements_only_in_validate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text('version = 1\n[profiles.simple]\nagent = "codex"\n', encoding="utf-8")
    local_path = tmp_path / ".pratfile"
    local_path.write_text('version=1\n[profiles.simple]\nagent="cc"\nmodel="local-model"\n')
    note = f"{local_path}: profile 'simple' replaces the profile from {global_path}"
    assert main(command) == 0
    expected = f"prat: note: {note}\n" if command == ["config", "validate"] else ""
    assert capsys.readouterr().err == expected
    assert main([*command, "--json"]) == 0
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["schema_version"] == 1
    assert captured.err == ""
    if command == ["list", "profiles"]:
        assert result["profiles"][0]["agent"] == "claude"
        assert result["profiles"][0]["options"]["model"] == "local-model"
    elif command == ["config", "validate"]:
        assert result == {
            "schema_version": 1,
            "valid": True,
            "files": [
                {
                    "scope": "global",
                    "path": str(global_path),
                    "exists": True,
                    "loaded": True,
                    "trusted": None,
                },
                {
                    "scope": "local",
                    "path": str(local_path),
                    "exists": True,
                    "loaded": True,
                    "trusted": True,
                },
            ],
            "problems": [],
            "notes": [note],
        }
    else:
        assert len(result["agents"]) == len(AGENTS)


def test_validate_text_reports_both_sources(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    local_path = tmp_path / ".pratfile"
    local_path.write_text("version=1\n")
    assert main(["config", "validate"]) == 0
    captured = capsys.readouterr()
    assert captured.out == f"Valid config: {global_path}, {local_path}\n"
    assert captured.err == ""


def test_config_path_json_lists_each_file_with_its_load_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    local_path = tmp_path / "sub/.pratfile"
    local_path.parent.mkdir()
    local_path.write_text("version=1\n")
    monkeypatch.chdir(local_path.parent)
    assert main(["config", "path", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "files": [
            {
                "scope": "global",
                "path": str(global_path),
                "exists": True,
                "loaded": True,
                "trusted": None,
            },
            {
                "scope": "local",
                "path": str(local_path),
                "exists": True,
                "loaded": True,
                "trusted": True,
            },
        ],
    }


@pytest.mark.usefixtures("real_trust")
def test_config_path_escapes_control_characters_in_a_directory_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    directory = tmp_path / "repo\x1b]0;owned\x07"
    directory.mkdir()
    (directory / ".pratfile").write_text("version=1\n")
    monkeypatch.chdir(directory)
    assert main(["config", "path"]) == 0
    shown = str(tmp_path / "repo\\x1b]0;owned\\x07")
    assert capsys.readouterr().out == (
        f"global  {global_path}\nlocal   {shown}/.pratfile "
        f"(untrusted, not loaded; prat trust '{shown}')\n"
    )


@pytest.mark.usefixtures("real_trust")
def test_config_path_points_a_pratfile_in_a_shared_folder_to_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o1777)
    (shared / ".pratfile").write_text("version=1\n")
    monkeypatch.chdir(shared)
    assert main(["config", "path"]) == 0
    assert capsys.readouterr().out == (
        f"global  {global_path}\nlocal   {shared / '.pratfile'} (untrusted, not loaded; its "
        "directory can be written by other users; pass it with --config)\n"
    )


@pytest.mark.usefixtures("real_trust")
def test_config_path_names_an_untrusted_local_file_and_how_to_trust_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    directory = tmp_path / "repo dir"
    directory.mkdir()
    (directory / ".pratfile").write_text("version=1\n")
    monkeypatch.chdir(directory)
    assert main(["config", "path"]) == 0
    assert capsys.readouterr().out == (
        f"global  {global_path}\nlocal   {directory / '.pratfile'} "
        f"(untrusted, not loaded; prat trust '{directory}')\n"
    )
    assert main(["config", "path", "--json"]) == 0
    local = json.loads(capsys.readouterr().out)["files"][1]
    assert (local["exists"], local["loaded"], local["trusted"]) == (True, False, False)


@pytest.mark.parametrize(("explicit", "lines"), [("other.toml", 2), ("global", 1)])
def test_config_path_with_config_keeps_the_global_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], explicit: str, lines: int
) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    chosen = global_path if explicit == "global" else tmp_path / explicit
    assert main(["config", "path", "--config", str(chosen)]) == 0
    expected = [f"global  {global_path}", f"local   {chosen} (--config)"]
    assert capsys.readouterr().out.splitlines() == expected[:lines]


def test_config_path_lists_both_files_and_init_keeps_the_global_target(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    local_path = tmp_path / ".pratfile"
    local_path.write_text("version=1\n")
    global_path = tmp_path / "config-home/pratfall/config.toml"
    assert main(["config", "path"]) == 0
    assert capsys.readouterr().out == (
        f"global  {global_path} (not created; prat config init)\nlocal   {local_path}\n"
    )
    assert main(["config", "init"]) == 0
    assert capsys.readouterr().out == f"Created {global_path}\n"
    assert global_path.is_file()
    assert local_path.read_text() == "version=1\n"


@pytest.mark.parametrize("source_layer", ["global", "local"])
@pytest.mark.parametrize("selector", ["cc", "work"])
def test_merged_native_validation_identifies_the_setting_source(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    source_layer: str,
    selector: str,
) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    local_path = tmp_path / ".pratfile"
    source, other = (
        (global_path, local_path) if source_layer == "global" else (local_path, global_path)
    )
    other.write_text(
        'version=1\n[profiles.work]\nagent="cc"\n' if selector == "work" else "version=1\n"
    )
    source.write_text('version=1\n[defaults]\nnative_args=["--output-format", "text"]\n')
    command = ["config", "validate"] if selector == "work" else [selector, "prompt", "--dry-run"]
    assert main([*command, "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["message"].startswith(
        f"{source}: defaults.native_args (selector {selector!r}):"
    )


@pytest.mark.parametrize("source_layer", ["global", "local"])
@pytest.mark.parametrize("selector", ["gm", "work"])
def test_inherited_capability_error_identifies_the_setting_source(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    source_layer: str,
    selector: str,
) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    local_path = tmp_path / ".pratfile"
    source, other = (
        (global_path, local_path) if source_layer == "global" else (local_path, global_path)
    )
    source.write_text("version=1\n[defaults]\nfast=true\n")
    other.write_text(
        'version=1\n[profiles.work]\nagent="gm"\n' if selector == "work" else "version=1\n"
    )
    assert main([selector, "prompt", "--dry-run", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "invalid_config"
    assert result["error"]["message"].startswith(
        f"{source}: defaults.fast (selector {selector!r}):"
    )


def test_cli_override_error_identifies_command_line(capsys: pytest.CaptureFixture[str]) -> None:
    path = init_config(cwd=Path.cwd(), env=os.environ)
    path.write_text("version=1\n[defaults]\nfast=true\n")
    assert main(["gm", "prompt", "--no-fast", "--dry-run", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["message"].startswith("--no-fast: Gemini does not support")


def test_validation_reports_single_source_for_global_file_alias(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = init_config(cwd=Path.cwd(), env=os.environ)
    alias = tmp_path / "alias.toml"
    alias.symlink_to(path)
    assert main(["config", "validate", "--config", str(alias), "--json"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert [file["path"] for file in json.loads(captured.out)["files"]] == [str(alias)]


def test_local_profile_replaces_global_native_arguments_before_validation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text(
        'version=1\n[profiles.work]\nagent="cc"\nnative_args=["--output-format", "text"]\n'
    )
    (tmp_path / ".pratfile").write_text('version=1\n[profiles.work]\nagent="cx"\n')
    assert main(["config", "validate", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True


def test_config_validate_checks_resolved_native_arguments(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        'version=1\n[defaults]\nnative_args=["--output-format", "text"]\n'
        '[profiles.bad]\nagent="claude"\n',
        encoding="utf-8",
    )
    assert main(["config", "validate", "--config", str(path), "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "invalid_arguments"
    assert f"{path}: defaults.native_args (selector 'bad')" in result["error"]["message"]
    assert "controlled by prat" in result["error"]["message"]


def test_profile_native_arguments_replace_invalid_defaults_during_validation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        'version=1\n[defaults]\nnative_args=["--output-format", "text"]\n'
        '[profiles.safe]\nagent="claude"\nnative_args=["--bare"]\n',
        encoding="utf-8",
    )
    assert main(["config", "validate", "--config", str(path)]) == 0
    assert capsys.readouterr().out == f"Valid config: {path}\n"


def test_profiles_list_resolved_model_and_effort(capsys: pytest.CaptureFixture[str]) -> None:
    path = init_config(cwd=Path.cwd(), env=os.environ)
    path.write_text(
        'version = 1\n[profiles.simple]\nagent = "codex"\nmodel = "gpt-5.6-luna"\neffort = "low"\n',
        encoding="utf-8",
    )
    assert main(["list", "profiles"]) == 0
    assert capsys.readouterr().out == (
        "NAME    AGENT  EXTENDS  SETS                           FROM\n"
        "simple  codex  -        model=gpt-5.6-luna effort=low  global\n"
    )
    assert main(["list", "profiles", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["profiles"] == [
        {
            "name": "simple",
            "agent": "codex",
            "extends": None,
            "source": str(path),
            "options": {
                "model": "gpt-5.6-luna",
                "provider": None,
                "effort": "low",
                "timeout": 3600.0,
                "max_prompt": 4194304,
                "max_budget_usd": None,
                "max_turns": None,
                "fast": None,
                "add_dirs": None,
                "attachments": None,
                "instructions": None,
                "instructions_file": None,
                "schema": None,
                "session_id": None,
                "native_args": [],
                "notify": None,
                "notify_method": None,
                "notify_after": None,
                "command_prefix": None,
                "env": None,
            },
            "prompt": None,
            "prompt_source": None,
            "parameters": [],
            "error": None,
        }
    ]


def test_profiles_text_lists_all_resolved_settings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        """version=1
[profiles.inspect]
agent="claude"
model="model-id"
effort="high"
timeout=42
max_prompt="16m"
max_budget_usd=2.5
max_turns=3
native_args=["--permission-mode", "two words"]
""",
        encoding="utf-8",
    )
    assert main(["list", "profiles", "--config", str(path)]) == 0
    assert capsys.readouterr().out.splitlines()[1] == (
        "inspect  claude  -        "
        "model=model-id effort=high timeout=42 max_prompt=16 MiB max_budget_usd=2.5 max_turns=3 "
        "native_args  local"
    )
    assert main(["help", "inspect", "--config", str(path)]) == 0
    assert capsys.readouterr().out.split("\n\nusage:")[0] == (
        f"inspect: profile for claude, local ({path})\n"
        "\n"
        "SETTING         VALUE                               ORIGIN\n"
        "model           model-id                            profiles.inspect (local)\n"
        "effort          high                                profiles.inspect (local)\n"
        "timeout         42                                  profiles.inspect (local)\n"
        "max_prompt      16 MiB                              profiles.inspect (local)\n"
        "max_budget_usd  2.5                                 profiles.inspect (local)\n"
        "max_turns       3                                   profiles.inspect (local)\n"
        'native_args     ["--permission-mode", "two words"]  profiles.inspect (local)'
    )


def test_profiles_text_shows_notify_settings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        'version=1\n[profiles.quiet]\nagent="claude"\nnotify=false\nnotify_method="bel"\n'
        "notify_after=0\n",
        encoding="utf-8",
    )
    assert main(["list", "profiles", "--config", str(path)]) == 0
    assert capsys.readouterr().out.splitlines()[1] == (
        "quiet  claude  -        notify=false notify_method=bel notify_after=0  local"
    )


def test_empty_profiles(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["list", "profiles"]) == 0
    assert capsys.readouterr().out == "No profiles configured.\n"


def test_profile_without_optional_settings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "config.toml"
    path.write_text('version=1\n[profiles.basic]\nagent="claude"\n', encoding="utf-8")
    assert main(["list", "profiles", "--config", str(path)]) == 0
    assert capsys.readouterr().out == (
        "NAME   AGENT   EXTENDS  SETS  FROM\nbasic  claude  -        -     local\n"
    )


def test_doctor_locates_wrappers_without_executing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    wrapper = tmp_path / "wrapper"
    wrapper.write_text("invalid executable content", encoding="utf-8")
    wrapper.chmod(0o700)
    path = tmp_path / "config.toml"
    path.write_text('version=1\n[agents.codex]\ncommand=["./wrapper", "codex"]\n', encoding="utf-8")
    assert main(["doctor", "--config", str(path), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    codex = next(agent for agent in result["agents"] if agent["agent"] == "codex")
    assert codex == {
        "agent": "codex",
        "executable": str(wrapper),
        "path": str(wrapper),
        "installed": True,
        "version": None,
        "version_error": None,
    }
    claude = next(agent for agent in result["agents"] if agent["agent"] == "claude")
    assert claude == {
        "agent": "claude",
        "executable": "claude",
        "path": None,
        "installed": False,
        "version": None,
        "version_error": None,
    }
    assert main(["doctor", "--config", str(path)]) == 0
    assert f"codex  {wrapper}" in capsys.readouterr().out.splitlines()


_NOT_INSTALLED_AFTER_CODEX = (
    "gemini, antigravity (agy), copilot, kiro (kiro-cli), cursor (agent), openclaw, hermes, "
    "opencode, kimi, goose, kilo, warp (oz), qwen, amp, reasonix, droid, vibe, crush, devin, "
    "cortex, grok, pi"
)


def _unchecked(config: Config) -> ConfigCheck:
    return ConfigCheck(config=config, files=(), file_lines=(), problems=(), notes=())


def _doctor_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "doctor-bin"
    directory.mkdir()
    for name in ("claude", "codex"):
        stub = directory / name
        stub.write_text(f"#!/bin/sh\necho {name} 1.0\n", encoding="utf-8")
        stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(directory))
    return directory


def _doctor_agent_lines(directory: Path) -> list[str]:
    return [
        "Agents: 2 installed",
        "NAME    PATH",
        f"claude  {directory / 'claude'}",
        f"codex   {directory / 'codex'}",
        f"not installed: {_NOT_INSTALLED_AFTER_CODEX}",
    ]


def test_doctor_reports_a_clean_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _doctor_bin(tmp_path, monkeypatch)
    global_path = init_config(cwd=tmp_path, env=os.environ)
    global_path.write_text('version=1\n[profiles.p]\nagent="claude"\n', encoding="utf-8")
    assert main(["doctor"]) == 0
    assert capsys.readouterr() == (
        "\n".join(
            [
                "Config",
                f"global  {global_path}",
                "",
                *_doctor_agent_lines(directory),
                "",
                "no problems found",
            ]
        )
        + "\n",
        "",
    )
    assert main(["doctor", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["files"] == [
        {
            "scope": "global",
            "path": str(global_path),
            "exists": True,
            "loaded": True,
            "trusted": None,
        }
    ]
    assert result["problems"] == []
    assert set(result) == {"schema_version", "agents", "files", "problems", "notes"}


def test_doctor_reports_a_config_typo_and_still_lists_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _doctor_bin(tmp_path, monkeypatch)
    global_path = init_config(cwd=tmp_path, env=os.environ)
    global_path.write_text('version=1\n[profiles.p]\nagnt="claude"\n', encoding="utf-8")
    problem = f"{global_path}: profiles.p: unknown field 'agnt'; did you mean 'agent'?"
    assert main(["doctor"]) == 2
    assert capsys.readouterr() == (
        "\n".join(
            [
                "Config",
                f"global  {global_path}",
                problem,
                "",
                *_doctor_agent_lines(directory),
                "",
                "1 problem found",
            ]
        )
        + "\n",
        f"prat: note: {global_path} did not load; agent commands set there are not applied\n",
    )
    assert main(["doctor", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "error"
    assert result["exit_code"] == 2
    assert result["error"] == {"code": "invalid_config", "message": problem}
    assert result["problems"] == [{"code": "invalid_config", "message": problem}]
    assert [record["agent"] for record in result["agents"] if record["installed"]] == [
        "claude",
        "codex",
    ]


@pytest.mark.usefixtures("real_trust")
def test_doctor_counts_an_untrusted_pratfile_on_its_file_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _doctor_bin(tmp_path, monkeypatch)
    wrapper = directory / "wrapped-codex"
    wrapper.write_text("#!/bin/sh\n", encoding="utf-8")
    wrapper.chmod(0o755)
    global_path = init_config(cwd=tmp_path, env=os.environ)
    global_path.write_text(
        'version=1\n[agents.codex]\ncommand=["wrapped-codex"]\n', encoding="utf-8"
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    local = repo / ".pratfile"
    local.write_text('version=1\n[agents.claude]\ncommand=["other-claude"]\n', encoding="utf-8")
    monkeypatch.chdir(repo)
    assert main(["doctor"]) == 2
    captured = capsys.readouterr()
    assert captured.out.splitlines()[:4] == [
        "Config",
        f"global  {global_path}",
        f"local   {local} (untrusted, not loaded; prat trust {repo})",
        "",
    ]
    assert f"claude  {directory / 'claude'}" in captured.out.splitlines()
    assert f"codex   {wrapper}" in captured.out.splitlines()
    assert captured.out.endswith("\n1 problem found\n")
    assert captured.err == (
        f"prat: note: {local} did not load; agent commands set there are not applied\n"
    )
    assert main(["doctor", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert [problem["message"] for problem in result["problems"]] == [
        (
            f"{local}: local config is not trusted; review it, then trust its directory and "
            f"everything under it with: prat trust {repo}"
        )
    ]
    assert result["files"][1]["trusted"] is False


@pytest.mark.usefixtures("real_trust")
def test_validate_and_doctor_report_a_broken_global_config_beside_an_untrusted_pratfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _doctor_bin(tmp_path, monkeypatch)
    global_path = init_config(cwd=tmp_path, env=os.environ)
    global_path.write_text("version=1\nbad=1\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    local = repo / ".pratfile"
    local.write_text("version=1\n", encoding="utf-8")
    monkeypatch.chdir(repo)
    untrusted = (
        f"{local}: local config is not trusted; review it, then trust its directory and "
        f"everything under it with: prat trust {repo}"
    )
    broken = f"{global_path}: unknown field 'bad'"
    assert main(["config", "validate"]) == 2
    assert capsys.readouterr().err.splitlines() == [f"prat: {untrusted}", f"prat: {broken}"]
    assert main(["config", "validate", "--json"]) == 2
    validated = json.loads(capsys.readouterr().out)["problems"]
    assert [problem["message"] for problem in validated] == [untrusted, broken]
    assert main(["doctor", "--json"]) == 2
    doctored = json.loads(capsys.readouterr().out)["problems"]
    assert [problem["message"] for problem in doctored] == [untrusted, broken]
    assert main(["doctor"]) == 2
    assert capsys.readouterr().out.endswith("\n2 problems found\n")


@pytest.mark.usefixtures("real_trust")
def test_validate_and_doctor_check_the_profiles_of_the_files_that_load_beside_a_load_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _doctor_bin(tmp_path, monkeypatch)
    global_path = init_config(cwd=tmp_path, env=os.environ)
    global_path.write_text(
        'version=1\n[profiles.bad]\nagent="codex"\nmax_turns=5\n'
        '[profiles.kid]\nextends="gone"\n'
        '[workflows.w]\nsteps=[{name="a", profile="nope"}]\n',
        encoding="utf-8",
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    local = repo / ".pratfile"
    local.write_text("version=1\n", encoding="utf-8")
    monkeypatch.chdir(repo)
    expected = [
        (
            f"{local}: local config is not trusted; review it, then trust its directory and "
            f"everything under it with: prat trust {repo}"
        ),
        f"{global_path}: profiles.bad.max_turns: Codex does not support a turn limit",
        f"{global_path}: profiles.kid.extends: unknown profile 'gone'",
        (
            f"{global_path}: workflows.w.steps[0].profile: unknown selector 'nope'; "
            "run 'prat list' to list choices"
        ),
    ]
    assert main(["config", "validate"]) == 2
    assert capsys.readouterr().err.splitlines() == [f"prat: {text}" for text in expected]
    assert main(["config", "validate", "--json"]) == 2
    validated = json.loads(capsys.readouterr().out)["problems"]
    assert [problem["message"] for problem in validated] == expected
    assert main(["doctor", "--json"]) == 2
    doctored = json.loads(capsys.readouterr().out)["problems"]
    assert [problem["message"] for problem in doctored] == expected
    assert main(["doctor"]) == 2
    assert capsys.readouterr().out.endswith("\n4 problems found\n")


def test_doctor_keeps_the_commands_of_a_file_that_loads_when_the_global_config_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _doctor_bin(tmp_path, monkeypatch)
    (directory / "my-gemini").write_text("#!/bin/sh\n", encoding="utf-8")
    (directory / "my-gemini").chmod(0o755)
    global_path = init_config(cwd=tmp_path, env=os.environ)
    global_path.write_text(
        'version=1\n[agents.codex]\ncommand=["missing-codex"]\nbad=1\n', encoding="utf-8"
    )
    local = tmp_path / "local.toml"
    local.write_text('version=1\n[agents.gemini]\ncommand=["my-gemini"]\n', encoding="utf-8")
    assert main(["doctor", "--config", str(local)]) == 2
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert lines[1:4] == [
        f"global  {global_path}",
        f"local   {local} (--config)",
        f"{global_path}: agents.codex: unknown field 'bad'",
    ]
    assert f"codex   {directory / 'codex'}" in lines
    assert f"gemini  {directory / 'my-gemini'}" in lines
    note = f"{global_path} did not load; agent commands set there are not applied"
    assert captured.err == f"prat: note: {note}\n"
    assert main(["doctor", "--config", str(local), "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["notes"] == [note]


@pytest.mark.usefixtures("real_trust")
def test_doctor_refuses_untrusted_unreadable_pratfile_without_reading_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _doctor_bin(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    (repo / ".pratfile").mkdir(parents=True)
    monkeypatch.chdir(repo)
    assert main(["doctor"]) == 2
    lines = capsys.readouterr().out.splitlines()
    assert lines[2:4] == [
        f"local   {repo / '.pratfile'} (untrusted, not loaded; prat trust {repo})",
        "",
    ]
    assert not any("not a regular file" in line for line in lines)


@pytest.mark.usefixtures("real_trust")
def test_doctor_reports_config_files_it_cannot_locate_and_still_lists_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _doctor_bin(tmp_path, monkeypatch)
    store = tmp_path / "state-home/pratfall/trusted.json"
    store.parent.mkdir(parents=True)
    store.write_text("{bad")
    (tmp_path / ".pratfile").write_text("version=1\n")
    assert main(["doctor"]) == 2
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert lines[0] == "Config"
    assert lines[1].startswith(f"{store}: invalid trust store")
    assert lines[3:] == [*_doctor_agent_lines(directory), "", "1 problem found"]
    assert captured.err == (
        "prat: note: the config files could not be located; agents use their built-in command\n"
    )
    assert main(["doctor", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["files"] == []
    assert result["problems"][0]["message"].startswith(f"{store}: invalid trust store")


def test_doctor_escapes_control_characters_from_the_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _doctor_bin(tmp_path, monkeypatch)
    global_path = init_config(cwd=tmp_path, env=os.environ)
    global_path.write_text(
        'version=1\n[agents.gemini]\ncommand=["my\\u001bgemini"]\n', encoding="utf-8"
    )
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "not installed: gemini (my\\x1bgemini), " in out
    assert "\x1b" not in out
    global_path.write_text('version=1\n[profiles."x\\u001b"]\nagent="claude"\n', encoding="utf-8")
    assert main(["doctor"]) == 2
    out = capsys.readouterr().out
    assert "profiles.x\\x1b" in out
    assert "\x1b" not in out


def test_doctor_names_a_configured_command_only_when_it_differs_from_the_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _doctor_bin(tmp_path, monkeypatch)
    global_path = init_config(cwd=tmp_path, env=os.environ)
    global_path.write_text(
        'version=1\n[agents.gemini]\ncommand=["my-gemini"]\n'
        '[agents.copilot]\ncommand=["copilot", "--flag"]\n',
        encoding="utf-8",
    )
    assert main(["doctor"]) == 0
    missing = next(
        line for line in capsys.readouterr().out.splitlines() if line.startswith("not installed:")
    )
    assert missing.startswith("not installed: gemini (my-gemini), antigravity (agy), copilot, ")


@pytest.mark.usefixtures("installed_agents")
def test_doctor_with_every_agent_installed_ends_the_table_at_the_last_agent(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["doctor"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[3] == f"Agents: {len(AGENTS)} installed"
    assert [line.split()[0] for line in lines[5:-2]] == [agent.name for agent in AGENTS]
    assert lines[-2:] == ["", "no problems found"]


def test_doctor_lists_every_relational_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _doctor_bin(tmp_path, monkeypatch)
    global_path = init_config(cwd=tmp_path, env=os.environ)
    global_path.write_text(
        'version=1\n[profiles.slow]\nagent="codex"\nmax_turns=5\n'
        '[profiles.child]\nextends="ghost"\n',
        encoding="utf-8",
    )
    assert main(["config", "validate"]) == 2
    problems = [line.removeprefix("prat: ") for line in capsys.readouterr().err.splitlines()]
    assert len(problems) == 2
    assert main(["doctor"]) == 2
    lines = capsys.readouterr().out.splitlines()
    assert lines[2:5] == [*problems, ""]
    assert lines[-1] == "2 problems found"
    assert main(["doctor", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert [problem["message"] for problem in result["problems"]] == problems
    assert result["error"]["message"] == "; ".join(problems)


def test_doctor_without_an_installed_agent_exits_127(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert main(["doctor"]) == 127
    lines = capsys.readouterr().out.splitlines()
    assert lines[3:5] == [
        "Agents: none installed",
        f"not installed: claude, codex, {_NOT_INSTALLED_AFTER_CODEX}",
    ]
    assert lines[-1] == "1 problem found"
    assert main(["doctor", "--json"]) == 127
    result = json.loads(capsys.readouterr().out)
    assert result["error"] == {"code": "executable_not_found", "message": "no agent is installed"}
    assert result["problems"] == [
        {"code": "executable_not_found", "message": "no agent is installed"}
    ]


def test_doctor_exits_with_the_first_problem_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    global_path = init_config(cwd=tmp_path, env=os.environ)
    global_path.write_text('version=1\n[profiles.x]\nextends="ghost"\n', encoding="utf-8")
    assert main(["doctor", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert [problem["code"] for problem in result["problems"]] == [
        "invalid_config",
        "executable_not_found",
    ]
    assert result["exit_code"] == 2


def test_doctor_versions_shows_versions_and_probe_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _doctor_bin(tmp_path, monkeypatch)
    (directory / "codex").write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    monkeypatch.setattr(doctor_module, "VERSION_TIMEOUT", 15.0)
    assert main(["doctor", "--versions"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[4:7] == [
        "NAME    PATH" + " " * (len(str(directory / "claude")) - 2) + "VERSION",
        f"claude  {directory / 'claude'}  claude 1.0",
        f"codex   {directory / 'codex'}   version probe exited with status 3",
    ]
    assert lines[-1] == "no problems found"


def _absolute_only(executable: str) -> str | None:
    return shutil.which(executable, path="")


def _version_config(tmp_path: Path, commands: dict[str, list[str]]) -> Path:
    path = tmp_path / "versions.toml"
    tables = ["version=1"]
    for agent, command in commands.items():
        tables.extend((f"[agents.{agent}]", f"command={json.dumps(command)}"))
    path.write_text("\n".join(tables), encoding="utf-8")
    return path


def test_doctor_versions_uses_literal_prefix_empty_stdin_and_stream_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PATH", "")
    evidence = tmp_path / "evidence.json"
    fake = tmp_path / "version.py"
    fake.write_text(
        "import json,pathlib,sys\n"
        f"pathlib.Path({str(evidence)!r}).write_text(json.dumps([sys.argv[1:], len(sys.stdin.buffer.read())]))\n"
        "sys.stdout.write('  tool 1.2.3\\n')\n"
        "sys.stderr.buffer.write(b'ignored invalid: \\xff')\n",
        encoding="utf-8",
    )
    config = _version_config(
        tmp_path,
        {"codex": [sys.executable, str(fake), "two words", "$TOKEN"]},
    )
    assert main(["doctor", "--versions", "--config", str(config), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    codex = next(agent for agent in result["agents"] if agent["agent"] == "codex")
    assert codex["version"] == "tool 1.2.3"
    assert codex["version_error"] is None
    assert json.loads(evidence.read_text(encoding="utf-8")) == [
        ["two words", "$TOKEN", "--version"],
        0,
    ]


def test_doctor_versions_run_through_the_command_prefix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PATH", "")
    evidence = tmp_path / "evidence.json"
    prefix = tmp_path / "prefix.py"
    prefix.write_text(
        "import json,pathlib,sys\n"
        f"pathlib.Path({str(evidence)!r}).write_text(json.dumps(sys.argv[1:]))\n"
        "sys.stdout.write('wrapped 4.5.6\\n')\n",
        encoding="utf-8",
    )
    config = tmp_path / "versions.toml"
    config.write_text(
        "version=1\n[defaults]\n"
        f"command_prefix={json.dumps([sys.executable, str(prefix), '--inject'])}\n"
        f"[agents.codex]\ncommand={json.dumps([sys.executable, 'agent-arg'])}\n",
        encoding="utf-8",
    )
    assert main(["doctor", "--versions", "--config", str(config), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    codex = next(agent for agent in result["agents"] if agent["agent"] == "codex")
    assert codex["executable"] == sys.executable
    assert codex["version"] == "wrapped 4.5.6"
    assert json.loads(evidence.read_text(encoding="utf-8")) == [
        "--inject",
        sys.executable,
        "agent-arg",
        "--version",
    ]


@pytest.mark.usefixtures("installed_agents")
def test_default_doctor_does_not_spawn(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("doctor started execution-only behavior")

    monkeypatch.setattr(doctor_module, "run", fail)
    monkeypatch.setattr(signal, "signal", fail)
    assert main(["doctor", "--json"]) == 0
    assert all(
        record["version"] is None for record in json.loads(capsys.readouterr().out)["agents"]
    )


def test_version_probe_killed_by_an_unnamed_signal_names_its_number() -> None:
    assert _version_result(ProcessResult(RawCapture(b""), b"", -200, 0)) == (
        None,
        "version probe died from signal 200",
    )


def test_version_stderr_fallback_reports_invalid_utf8() -> None:
    assert _version_result(ProcessResult(RawCapture(b""), b"tool \xff", 0, 0)) == (
        None,
        "version output is not valid UTF-8",
    )


def test_version_selection_strips_unicode_whitespace_before_stderr_fallback() -> None:
    fallback = _version_result(
        ProcessResult(RawCapture("\u2003".encode()), b" fallback 3.0 \n", 0, 0)
    )
    empty = _version_result(ProcessResult(RawCapture("\u2003".encode()), "\u2002".encode(), 0, 0))
    assert fallback == ("fallback 3.0", None)
    assert empty == (None, "version probe returned no version text")


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("import sys;sys.stderr.write('fallback 2.0\\n')", None),
        ("import sys;sys.stdout.write('bad');sys.exit(9)", "status 9"),
        (
            "import os,signal;os.kill(os.getpid(),signal.SIGKILL)",
            "version probe died from SIGKILL (signal 9)",
        ),
        ("pass", "no version text"),
        ("import os;os.write(1,b'\\xff')", "not valid UTF-8"),
        ("import os;os.write(1,b'x'*65537)", "exceeded 65536 bytes"),
        ("import os;os.write(2,b'x'*65537)", "exceeded 65536 bytes"),
    ],
)
def test_doctor_versions_reports_diagnostic_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    code: str,
    message: str | None,
) -> None:
    monkeypatch.setenv("PATH", "")
    config = _version_config(tmp_path, {"codex": [sys.executable, "-c", code]})
    assert main(["doctor", "--versions", "--config", str(config), "--json"]) == 0
    codex = next(
        agent
        for agent in json.loads(capsys.readouterr().out)["agents"]
        if agent["agent"] == "codex"
    )
    if message is None:
        assert codex["version"] == "fallback 2.0"
        assert codex["version_error"] is None
    else:
        assert codex["version"] is None
        assert message in codex["version_error"]


def test_doctor_version_timeout_is_diagnostic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _version_config(
        tmp_path, {"codex": [sys.executable, "-c", "import time;time.sleep(30)"]}
    )
    loaded = load_config(config, cwd=tmp_path, env=os.environ)
    assert (
        _doctor(
            _unchecked(loaded),
            json_mode=True,
            versions=True,
            cwd=tmp_path,
            which=_absolute_only,
            version_timeout=0.05,
        )
        == 0
    )
    codex = next(
        agent
        for agent in json.loads(capsys.readouterr().out)["agents"]
        if agent["agent"] == "codex"
    )
    assert codex["version"] is None
    assert "0.05 second timeout" in codex["version_error"]


@pytest.mark.parametrize(
    ("code", "timeout", "cell"),
    [
        ("import time;time.sleep(30)", 0.05, "version probe exceeded the 0.05 second timeout"),
        ("import os;os.write(1,b'x'*65537)", 30.0, "version probe stdout exceeded 65536 bytes"),
    ],
)
def test_doctor_version_runner_failures_read_as_version_probe_failures(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], code: str, timeout: float, cell: str
) -> None:
    config = _version_config(tmp_path, {"codex": [sys.executable, "-c", code]})
    loaded = load_config(config, cwd=tmp_path, env=os.environ)
    checked = _unchecked(loaded)
    assert (
        _doctor(
            checked,
            json_mode=False,
            versions=True,
            cwd=tmp_path,
            which=_absolute_only,
            version_timeout=timeout,
        )
        == 0
    )
    assert f"codex  {sys.executable}  {cell}" in capsys.readouterr().out.splitlines()


@pytest.mark.usefixtures("installed_agents")
def test_run_fast_flags_are_tri_state(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = tmp_path / "fast.toml"
    config.write_text("version=1\n[defaults]\nfast=false\n", encoding="utf-8")
    assert main(["cx", "prompt", "--config", str(config), "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["fast"] is False
    assert main(["cx", "prompt", "--fast", "--config", str(config), "--dry-run", "--json"]) == 0
    enabled = json.loads(capsys.readouterr().out)
    assert enabled["fast"] is True
    assert 'service_tier="priority"' in enabled["argv"]


@pytest.mark.parametrize(
    ("flags", "fast"), [(["--fast", "--no-fast"], False), (["--no-fast", "--fast"], True)]
)
@pytest.mark.usefixtures("installed_agents")
def test_run_last_fast_flag_wins(
    flags: list[str], fast: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["cx", "prompt", *flags, "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["fast"] is fast


def test_run_rejects_fast_override_for_unsupported_agent(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["gm", "prompt", "--no-fast", "--dry-run", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "invalid_arguments"
    assert "does not support a fast-mode override" in result["error"]["message"]


def test_run_notify_flags_are_tri_state() -> None:
    assert _parse_run(["cx", "prompt", "--notify"]).options.notify is True
    assert _parse_run(["cx", "prompt", "--no-notify"]).options.notify is False


@pytest.mark.parametrize(
    ("flags", "notify"),
    [(["--notify", "--no-notify"], False), (["--no-notify", "--notify"], True)],
)
def test_run_last_notify_flag_wins(flags: list[str], notify: bool) -> None:
    assert _parse_run(["cx", "prompt", *flags]).options.notify is notify


@pytest.mark.parametrize("flag", ["--notify", "--no-notify"])
def test_notify_flags_are_treated_as_run_options_like_fast(
    capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    assert main([flag, "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error"] == {
        "code": "invalid_arguments",
        "message": "a selector is required; run 'prat --help'",
    }


@pytest.mark.parametrize("chosen", [signal.SIGINT, signal.SIGTERM])
def test_doctor_version_interruption_during_probe_stops_and_restores_handlers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    chosen: signal.Signals,
) -> None:
    previous = {
        candidate: signal.getsignal(candidate) for candidate in (signal.SIGINT, signal.SIGTERM)
    }
    ready = tmp_path / "ready"
    later = tmp_path / "later"
    fake = tmp_path / "interrupt.py"
    fake.write_text(
        "import pathlib,sys,time\n"
        "mode=sys.argv[1]\n"
        f"ready=pathlib.Path({str(ready)!r});later=pathlib.Path({str(later)!r})\n"
        "(ready if mode == 'wait' else later).write_text(str(__import__('os').getpid()))\n"
        "time.sleep(30) if mode == 'wait' else print('later')\n",
        encoding="utf-8",
    )
    config = _version_config(
        tmp_path,
        {
            "codex": [sys.executable, str(fake), "wait"],
            "gemini": [sys.executable, str(fake), "later"],
        },
    )

    def interrupt() -> None:
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        os.kill(os.getpid(), chosen)

    loaded = load_config(config, cwd=tmp_path, env=os.environ)
    sender = threading.Thread(target=interrupt)
    sender.start()
    try:
        exit_code = _doctor(
            _unchecked(loaded),
            json_mode=True,
            versions=True,
            cwd=tmp_path,
            which=_absolute_only,
            version_timeout=15.0,
        )
    finally:
        sender.join()
    assert exit_code == 128 + chosen
    result = json.loads(capsys.readouterr().out)
    assert list(result)[:4] == ["schema_version", "status", "exit_code", "error"]
    assert result["status"] == "interrupted"
    assert result["exit_code"] == 128 + chosen
    assert result["error"]["code"] == "interrupted"
    assert not later.exists()
    assert {candidate: signal.getsignal(candidate) for candidate in previous} == previous
    pid = int(ready.read_text(encoding="utf-8"))
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_interrupted_text_doctor_versions_ends_with_check_interrupted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = "import os,signal,time;os.kill(os.getppid(),signal.SIGINT);time.sleep(30)"
    config = _version_config(tmp_path, {"codex": [sys.executable, "-c", code]})
    loaded = load_config(config, cwd=tmp_path, env=os.environ)
    checked = _unchecked(loaded)
    assert (
        _doctor(checked, json_mode=False, versions=True, cwd=tmp_path, which=_absolute_only) == 130
    )
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert lines[:2] == ["Config", ""]
    assert lines[2] == "Agents: 1 installed"
    assert lines[-2:] == ["", "check interrupted"]
    assert captured.err == "prat: interrupted by SIGINT (signal 2)\n"


def test_text_doctor_interrupted_during_discovery_shows_no_agent_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _version_config(tmp_path, {"codex": [sys.executable, "-c", "print('later')"]})
    loaded = load_config(config, cwd=tmp_path, env=os.environ)
    lookups: list[str] = []

    def interrupt_after_one(executable: str) -> None:
        lookups.append(executable)
        if len(lookups) == 2:
            os.kill(os.getpid(), signal.SIGINT)

    checked = _unchecked(loaded)
    assert (
        _doctor(checked, json_mode=False, versions=True, cwd=tmp_path, which=interrupt_after_one)
        == 130
    )
    captured = capsys.readouterr()
    assert captured.out == "Config\n\ncheck interrupted\n"
    assert captured.err == "prat: interrupted by SIGINT (signal 2)\n"


@pytest.mark.parametrize("chosen", [signal.SIGINT, signal.SIGTERM])
def test_doctor_version_interruption_during_discovery_is_normalized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    chosen: signal.Signals,
) -> None:
    config = _version_config(tmp_path, {"codex": [sys.executable, "-c", "print('later')"]})
    previous = {
        candidate: signal.getsignal(candidate) for candidate in (signal.SIGINT, signal.SIGTERM)
    }
    discoveries = 0

    def interrupt_discovery(_executable: str) -> None:
        nonlocal discoveries
        discoveries += 1
        os.kill(os.getpid(), chosen)

    def fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("doctor launched a version probe")

    monkeypatch.setattr(shutil, "which", interrupt_discovery)
    monkeypatch.setattr(doctor_module, "run", fail)
    assert main(["doctor", "--versions", "--config", str(config), "--json"]) == 128 + chosen
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "interrupted"
    assert result["exit_code"] == 128 + chosen
    assert discoveries == 1
    assert {candidate: signal.getsignal(candidate) for candidate in previous} == previous


def test_doctor_version_interruption_before_first_inventory_item_is_normalized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _version_config(tmp_path, {"codex": [sys.executable, "-c", "print('later')"]})
    config.write_text(
        config.read_text(encoding="utf-8") + '\n[profiles.x]\nextends="ghost"\n', encoding="utf-8"
    )

    def interrupt_before_inventory(
        loaded: Config, which: Which, interruption: InterruptionState | None = None
    ) -> list[AgentCheck]:
        assert interruption is not None
        os.kill(os.getpid(), signal.SIGINT)
        return _doctor_inventory(loaded, which, interruption)

    def fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("doctor launched a version probe")

    monkeypatch.setattr(doctor_module, "_doctor_inventory", interrupt_before_inventory)
    monkeypatch.setattr(doctor_module, "run", fail)
    assert main(["doctor", "--versions", "--config", str(config), "--json"]) == 130
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "interrupted"
    assert result["exit_code"] == 130
    assert result["agents"] == []
    assert [problem["message"] for problem in result["problems"]] == [
        f"{config}: profiles.x.extends: unknown profile 'ghost'"
    ]


def test_doctor_version_interruption_during_handler_install_is_normalized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _version_config(tmp_path, {"codex": [sys.executable, "-c", "print('later')"]})
    previous = {
        candidate: signal.getsignal(candidate) for candidate in (signal.SIGINT, signal.SIGTERM)
    }
    actual_signal = signal.signal
    installations = 0

    def interrupt_after_install(
        chosen: signal.Signals,
        handler: Callable[[int, FrameType | None], None] | int | None,
    ) -> Callable[[int, FrameType | None], None] | int | None:
        nonlocal installations
        prior = actual_signal(chosen, handler)
        installations += 1
        if installations == 1:
            os.kill(os.getpid(), signal.SIGINT)
        return prior

    def fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("doctor launched a version probe")

    monkeypatch.setattr(signal, "signal", interrupt_after_install)
    monkeypatch.setattr(doctor_module, "run", fail)
    assert main(["doctor", "--versions", "--config", str(config), "--json"]) == 130
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "interrupted"
    assert result["exit_code"] == 130
    assert result["agents"] == []
    assert {candidate: signal.getsignal(candidate) for candidate in previous} == previous


@pytest.mark.parametrize("chosen", [signal.SIGINT, signal.SIGTERM])
def test_doctor_version_interruption_during_probe_selection_prevents_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    chosen: signal.Signals,
) -> None:
    path = _version_config(tmp_path, {"codex": [sys.executable, "-c", "print('later')"]})
    loaded = load_config(path, cwd=Path.cwd(), env=os.environ)
    previous = {
        candidate: signal.getsignal(candidate) for candidate in (signal.SIGINT, signal.SIGTERM)
    }

    class InterruptingCommands(Mapping[str, tuple[str, ...]]):
        def __init__(self) -> None:
            self.codex_lookups = 0

        def __getitem__(self, key: str) -> tuple[str, ...]:
            command = loaded.commands[key]
            if key == "codex":
                self.codex_lookups += 1
                if self.codex_lookups == 2:
                    os.kill(os.getpid(), chosen)
            return command

        def __iter__(self) -> Iterator[str]:
            return iter(loaded.commands)

        def __len__(self) -> int:
            return len(loaded.commands)

    commands = InterruptingCommands()

    def fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("doctor launched a version probe")

    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(doctor_module, "run", fail)
    assert (
        _doctor(
            _unchecked(replace(loaded, commands=commands)),
            json_mode=True,
            versions=True,
            cwd=tmp_path,
            which=_absolute_only,
        )
        == 128 + chosen
    )
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "interrupted"
    assert result["exit_code"] == 128 + chosen
    assert commands.codex_lookups == 2
    assert {candidate: signal.getsignal(candidate) for candidate in previous} == previous


def test_doctor_version_interruption_during_result_preparation_is_normalized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PATH", "")
    config = _version_config(tmp_path, {"codex": [sys.executable, "-c", "print('1.0')"]})
    launches = 0
    agent_lines_calls = 0
    real_agent_lines = doctor_module._agent_lines

    def counting_run(
        invocation: Invocation,
        cwd: Path,
        timeout: float,
        *,
        limits: RunLimits,
    ) -> ProcessResult:
        nonlocal launches
        launches += 1
        return run_process(invocation, cwd, timeout, limits=limits)

    def interrupt_agent_lines(
        records: Sequence[AgentCheck], *, versions: bool, complete: bool
    ) -> list[str]:
        nonlocal agent_lines_calls
        agent_lines_calls += 1
        if agent_lines_calls == 1:
            os.kill(os.getpid(), signal.SIGINT)
        return real_agent_lines(records, versions=versions, complete=complete)

    monkeypatch.setattr(doctor_module, "run", counting_run)
    monkeypatch.setattr(doctor_module, "_agent_lines", interrupt_agent_lines)
    assert main(["doctor", "--versions", "--config", str(config), "--json"]) == 130
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "interrupted"
    assert result["exit_code"] == 130
    assert launches == 1


@pytest.mark.parametrize("chosen", [signal.SIGINT, signal.SIGTERM])
def test_doctor_version_interruption_after_probe_prevents_next_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    chosen: signal.Signals,
) -> None:
    monkeypatch.setenv("PATH", "")
    first = tmp_path / "first"
    later = tmp_path / "later"
    fake = tmp_path / "version.py"
    fake.write_text(
        "import pathlib,sys\n"
        f"first=pathlib.Path({str(first)!r});later=pathlib.Path({str(later)!r})\n"
        "(first if sys.argv[1] == 'first' else later).write_text('launched')\n"
        "print('1.0')\n",
        encoding="utf-8",
    )
    config = _version_config(
        tmp_path,
        {
            "codex": [sys.executable, str(fake), "first"],
            "gemini": [sys.executable, str(fake), "later"],
        },
    )
    previous = {
        candidate: signal.getsignal(candidate) for candidate in (signal.SIGINT, signal.SIGTERM)
    }
    launches = 0

    def interrupt_after_run(
        invocation: Invocation,
        cwd: Path,
        timeout: float,
        *,
        limits: RunLimits,
    ) -> ProcessResult:
        nonlocal launches
        process = run_process(invocation, cwd, timeout, limits=limits)
        launches += 1
        os.kill(os.getpid(), chosen)
        return process

    monkeypatch.setattr(doctor_module, "run", interrupt_after_run)
    assert main(["doctor", "--versions", "--config", str(config), "--json"]) == 128 + chosen
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "interrupted"
    assert result["exit_code"] == 128 + chosen
    assert launches == 1
    assert first.exists()
    assert not later.exists()
    assert {candidate: signal.getsignal(candidate) for candidate in previous} == previous


@pytest.mark.parametrize(
    "arguments", [["unknown"], ["config"], ["list", "agents", "--bad"], ["--con", "x"]]
)
def test_syntax_errors_return_two(arguments: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(arguments) == 2
    assert capsys.readouterr().err.startswith("prat: ")


def test_syntax_errors_honor_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--json", "unknown"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "error"
    assert result["exit_code"] == 2
    assert result["error"]["code"] == "invalid_arguments"


def test_config_errors_honor_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "missing.toml"
    assert main(["list", "profiles", "--config", str(path), "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "invalid_config"
    assert result["error"]["message"] == f"{path}: config file does not exist"


def test_unknown_user_config_path_error_honors_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert (
        main(["list", "profiles", "--config", "~definitely_no_such_user_xyz/config.toml", "--json"])
        == 2
    )
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "error"
    assert result["exit_code"] == 2
    assert result["error"]["code"] == "invalid_config"
    assert "absolute path or a valid ~user path" in result["error"]["message"]


def test_json_after_delimiter_is_not_an_output_flag(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["list", "agents", "--", "--json"]) == 2
    assert capsys.readouterr().err.startswith("prat: ")


def test_module_entry_point_works_outside_repo(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "pratfall", "--version"],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0
    assert result.stdout == f"prat {__version__}\n"


def test_new_agents_probe_independent_version_argv_with_empty_stdin(
    native_contract_config: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", "")
    log = native_contract_config.parent / "native-calls.jsonl"
    assert main(["--config", str(native_contract_config), "doctor", "--json"]) == 0
    discovery = json.loads(capsys.readouterr().out)
    assert all(record["version"] is None for record in discovery["agents"])
    assert not log.exists()
    assert main(["--config", str(native_contract_config), "doctor", "--versions", "--json"]) == 0
    inventory = json.loads(capsys.readouterr().out)
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert {call["agent"]: call["argv"] for call in calls} == {
        "kimi": ["--version"],
        "kilo": ["--version"],
        "goose": ["--version"],
        "warp": ["--version"],
        "qwen": ["--version"],
        "amp": ["version"],
        "reasonix": ["--version"],
        "droid": ["--version"],
        "vibe": ["--version"],
        "crush": ["--version"],
        "devin": ["--version"],
        "cortex": ["--version"],
        "grok": ["--version"],
        "pi": ["--version"],
    }
    assert len(calls) == 14
    for record in inventory["agents"]:
        if record["agent"] in {call["agent"] for call in calls}:
            assert record["version"] == f"{record['agent']} opaque version 1.0"
            assert record["version_error"] is None


@pytest.mark.parametrize("json_mode", [False, True])
def test_templates_listing_is_sorted_and_versioned(
    json_mode: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / ".pratfile"
    config.write_text(
        'version=1\n[templates.zed]\nprompt="last"\n[templates.alpha]\nprompt="Review\\n$input"\n',
        encoding="utf-8",
    )
    assert main(["list", "templates", *(["--json"] if json_mode else [])]) == 0
    output = capsys.readouterr().out
    if json_mode:
        assert json.loads(output) == {
            "schema_version": 1,
            "templates": [
                {
                    "name": "alpha",
                    "prompt": "Review\n$input",
                    "source": str(config),
                    "parameters": [],
                },
                {"name": "zed", "prompt": "last", "source": str(config), "parameters": []},
            ],
        }
    else:
        assert output == (
            "NAME   PARAMETERS  FROM\nalpha  -           local\nzed    -           local\n"
        )


def test_empty_templates_listing(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["list", "templates"]) == 0
    assert capsys.readouterr().out == "No templates configured.\n"


def test_agents_inventory_exposes_extra_directory_support(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["list", "agents", "--json"]) == 0
    records = json.loads(capsys.readouterr().out)["agents"]
    assert {record["name"] for record in records if record["capabilities"]["add_dirs"]} == {
        "claude",
        "codex",
        "gemini",
        "qwen",
        "copilot",
    }


def test_templates_listing_shows_parameters(capsys: pytest.CaptureFixture[str]) -> None:
    config = Path(".pratfile")
    config.write_text(
        'version=1\n[templates.fill]\nprompt="Fix $a in ${b} and $a $input"\n', encoding="utf-8"
    )
    assert main(["list", "templates"]) == 0
    assert capsys.readouterr().out == "NAME  PARAMETERS  FROM\nfill  a, b        local\n"
    assert main(["list", "templates", "--json"]) == 0
    record = json.loads(capsys.readouterr().out)["templates"][0]
    assert record["parameters"] == ["a", "b"]


def test_profiles_listing_shows_prompt_and_parameters(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        'version=1\n[profiles.base]\nagent="claude"\nprompt="Tidy $folder"\n'
        '[profiles.plain]\nagent="claude"\n',
        encoding="utf-8",
    )
    assert main(["list", "profiles", "--config", str(path)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[1:] == [
        "base   claude  -        prompt (folder)  local",
        "plain  claude  -        -                local",
    ]
    assert main(["list", "profiles", "--json", "--config", str(path)]) == 0
    records = json.loads(capsys.readouterr().out)["profiles"]
    assert [(r["name"], r["prompt"], r["prompt_source"], r["parameters"]) for r in records] == [
        ("base", "Tidy $folder", str(path), ["folder"]),
        ("plain", None, None, []),
    ]


def test_profiles_json_shows_inherited_prompt(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        'version=1\n[profiles.base]\nagent="claude"\nprompt="Tidy $folder"\n'
        '[profiles.child]\nextends="base"\n',
        encoding="utf-8",
    )
    assert main(["list", "profiles", "--json", "--config", str(path)]) == 0
    records = json.loads(capsys.readouterr().out)["profiles"]
    child = next(r for r in records if r["name"] == "child")
    assert (child["prompt"], child["prompt_source"], child["parameters"]) == (
        "Tidy $folder",
        str(path),
        ["folder"],
    )


NO_EACH = {
    "each": None,
    "split": None,
    "as": None,
    "max_parallel": None,
    "max_items": None,
    "overflow": None,
}

FAN_OUT_CONFIG = (
    "version=1\n"
    '[profiles.clean]\nagent="codex"\nprompt="Clean $folder $input"\n'
    '[profiles.pack]\nagent="codex"\nprompt="Pack $level"\n'
    '[profiles.verify]\nagent="codex"\nprompt="Verify $report $folder"\n'
    '[workflows.tidy]\nsteps=[{name="clean",profile="clean"},'
    '{name="pack",profile="pack",after=[]},'
    '{name="check",profile="verify",after=["clean","pack"],input="none",bind={report="pack"}}]\n'
    '[workflows.alpha]\nparallel=false\nsteps=[{name="s",profile="cx"}]\n'
)


@pytest.mark.parametrize("json_mode", [False, True])
def test_workflows_listing_is_sorted_and_versioned(
    json_mode: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / ".pratfile"
    config.write_text(FAN_OUT_CONFIG, encoding="utf-8")
    assert main(["list", "workflows", *(["--json"] if json_mode else [])]) == 0
    output = capsys.readouterr().out
    if json_mode:
        assert json.loads(output) == {
            "schema_version": 1,
            "workflows": [
                {
                    "name": "alpha",
                    "parallel": False,
                    "parameters": [],
                    "source": str(config),
                    "steps": [
                        {
                            "name": "s",
                            "profile": "cx",
                            "after": [],
                            "input": "upstream",
                            "bind": {},
                            **NO_EACH,
                        }
                    ],
                },
                {
                    "name": "tidy",
                    "parallel": True,
                    "parameters": ["folder", "level"],
                    "source": str(config),
                    "steps": [
                        {
                            "name": "clean",
                            "profile": "clean",
                            "after": [],
                            "input": "upstream",
                            "bind": {},
                            **NO_EACH,
                        },
                        {
                            "name": "pack",
                            "profile": "pack",
                            "after": [],
                            "input": "upstream",
                            "bind": {},
                            **NO_EACH,
                        },
                        {
                            "name": "check",
                            "profile": "verify",
                            "after": ["clean", "pack"],
                            "input": "none",
                            "bind": {"report": "pack"},
                            **NO_EACH,
                        },
                    ],
                },
            ],
        }
    else:
        assert output == (
            "NAME   STEPS               PARAMETERS     FROM\n"
            "alpha  s                   -              local\n"
            "tidy   clean, pack, check  folder, level  local\n"
        )


def test_workflow_help_shows_one_row_per_step(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / ".pratfile"
    config.write_text(FAN_OUT_CONFIG, encoding="utf-8")
    assert main(["help", "tidy"]) == 0
    assert capsys.readouterr().out.split("\n\nusage:")[0] == (
        f"tidy: workflow, local ({config})\n"
        "parameters: folder, level\n"
        "\n"
        "STEP   PROFILE  AFTER        OPTIONS\n"
        "clean  clean    -            -\n"
        "pack   pack     -            -\n"
        "check  verify   clean, pack  input=none bind=report:pack"
    )
    assert main(["alpha", "--help"]) == 0
    assert capsys.readouterr().out.split("\n\nusage:")[0] == (
        f"alpha: workflow, local ({config})\n"
        "parallel: false\n"
        "\n"
        "STEP  PROFILE  AFTER  OPTIONS\n"
        "s     cx       -      -"
    )


EACH_CONFIG = (
    "version=1\n"
    '[profiles.items]\nagent="codex"\nprompt="List"\n'
    '[profiles.fix]\nagent="codex"\nprompt="Fix $file"\n'
    '[workflows.w]\nsteps=[{name="list",profile="items"},'
    '{name="a",profile="fix",each="list",as="file"},'
    '{name="b",profile="fix",after=["list"],each="list",split="json",max_parallel=2,as="file"}]\n'
)


def test_workflows_listing_shows_each_settings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / ".pratfile"
    config.write_text(EACH_CONFIG, encoding="utf-8")
    assert main(["list", "workflows"]) == 0
    assert capsys.readouterr().out.splitlines()[1] == "w     list, a, b  -           local"
    assert main(["help", "w"]) == 0
    assert capsys.readouterr().out.split("\n\n")[1] == (
        "STEP  PROFILE  AFTER  OPTIONS\n"
        "list  items    -      -\n"
        "a     fix      list   each=list as=file\n"
        "b     fix      list   each=list split=json as=file max_parallel=2"
    )
    assert main(["list", "workflows", "--json"]) == 0
    steps = json.loads(capsys.readouterr().out)["workflows"][0]["steps"]
    assert [{key: step[key] for key in NO_EACH} for step in steps] == [
        NO_EACH,
        {**NO_EACH, "each": "list", "split": "lines", "as": "file", "max_parallel": 4}
        | {"max_items": 4096, "overflow": "error"},
        {**NO_EACH, "each": "list", "split": "json", "as": "file", "max_parallel": 2}
        | {"max_items": 4096, "overflow": "error"},
    ]


def test_workflows_listing_shows_item_limits_only_when_set(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / ".pratfile"
    config.write_text(
        "version=1\n"
        '[profiles.items]\nagent="codex"\nprompt="List"\n'
        '[profiles.fix]\nagent="codex"\nprompt="Fix $file"\n'
        '[workflows.w]\nsteps=[{name="list",profile="items"},'
        '{name="a",profile="fix",each="list",as="file",max_items=10},'
        '{name="b",profile="fix",after=["list"],each="list",as="file",overflow="truncate"},'
        '{name="c",profile="fix",after=["list"],each="list",as="file",max_parallel="all",'
        'max_items=4096,overflow="error"}]\n',
        encoding="utf-8",
    )
    assert main(["help", "w"]) == 0
    assert capsys.readouterr().out.split("\n\n")[1] == (
        "STEP  PROFILE  AFTER  OPTIONS\n"
        "list  items    -      -\n"
        "a     fix      list   each=list as=file max_items=10\n"
        "b     fix      list   each=list as=file overflow=truncate\n"
        "c     fix      list   each=list as=file max_parallel=64"
    )
    assert main(["list", "workflows", "--json"]) == 0
    steps = json.loads(capsys.readouterr().out)["workflows"][0]["steps"]
    assert [(step["max_items"], step["overflow"]) for step in steps] == [
        (None, None),
        (10, "error"),
        (4096, "truncate"),
        (4096, "error"),
    ]


def test_empty_workflows_listing(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["list", "workflows"]) == 0
    assert capsys.readouterr().out == "No workflows configured.\n"


def test_empty_workflows_listing_as_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["list", "workflows", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"schema_version": 1, "workflows": []}


def test_workflows_listing_reports_the_defining_layer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    global_path = tmp_path / "config-home/pratfall/config.toml"
    global_path.parent.mkdir(parents=True)
    global_path.write_text(
        'version=1\n[workflows.shared]\nsteps=[{name="g",profile="cx"}]\n', encoding="utf-8"
    )
    local_path = tmp_path / ".pratfile"
    local_path.write_text(
        'version=1\n[workflows.mine]\nsteps=[{name="l",profile="cx"}]\n', encoding="utf-8"
    )
    assert main(["list", "workflows"]) == 0
    assert capsys.readouterr().out == (
        "NAME    STEPS  PARAMETERS  FROM\n"
        "mine    l      -           local\n"
        "shared  g      -           global\n"
    )
    assert main(["help", "shared"]) == 0
    assert capsys.readouterr().out.startswith(f"shared: workflow, global ({global_path})\n")


def test_workflows_listing_rejects_extra_arguments(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["list", "workflows", "extra"]) == 2
    assert capsys.readouterr().err == "prat: unrecognized argument: extra\n"


def test_config_validate_reports_workflow_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "bad.toml"
    path.write_text(
        'version=1\n[workflows.w]\nsteps=[{name="x",profile="nope"}]\n', encoding="utf-8"
    )
    assert main(["config", "validate", "--config", str(path)]) != 0
    assert "workflows.w.steps[0].profile: unknown selector 'nope'" in capsys.readouterr().err


def test_doctor_inventory_reports_paths_from_the_given_lookup() -> None:
    found = {"codex": "/opt/bin/codex"}
    records = _doctor_inventory(Config(Path("config.toml")), found.get)
    codex = next(record for record in records if record.agent == "codex")
    claude = next(record for record in records if record.agent == "claude")
    assert codex.path == "/opt/bin/codex"
    assert codex.installed is True
    assert claude.path is None
    assert claude.installed is False


def test_unknown_template_is_rejected_from_config_data() -> None:
    template = PromptTemplate("Review $input", Path("config.toml"))
    config = Config(Path("config.toml"), templates={"review": template})
    assert dispatch_module._active_template(config, _parse_run(["cc", "-t", "review"])) == (
        "Review $input",
        "template 'review'",
    )
    assert dispatch_module._active_template(config, _parse_run(["cc"])) is None
    with pytest.raises(PratError, match="unknown template 'missing'"):
        dispatch_module._active_template(config, _parse_run(["cc", "-t", "missing"]))


def test_prepare_run_rejects_schema_with_extract_before_reading_the_prompt(
    tmp_path: Path,
) -> None:
    parsed = replace(_parse_run(["cc", "task", "--extract"]), options=Options(schema="s.json"))
    config = Config(tmp_path / "config.toml")
    resolved = resolve_profile(config, "cc", parsed.options)
    with (
        ExitStack() as resources,
        pytest.raises(PratError, match="--extract cannot be combined with --schema"),
    ):
        dispatch_module._prepare_run(
            parsed, config, resolved, tmp_path, dispatch_module._RunState(resources=resources), ()
        )


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (
            ["cc", "--modle", "opus", "hi"],
            "unrecognized argument: --modle; did you mean '--model'?",
        ),
        (
            ["cc", "--modle=opus", "hi"],
            "unrecognized argument: --modle=opus; did you mean '--model'?",
        ),
        (["cc", "--bogus", "hi"], "unrecognized argument: --bogus"),
        (["list", "agents", "--jsno"], "unrecognized argument: --jsno; did you mean '--json'?"),
        (["list", "agents", "--bogus"], "unrecognized argument: --bogus"),
        (["list", "agents", "--bogus", "--other"], "unrecognized argument: --bogus"),
        (["doctor", "--version"], "unrecognized argument: --version; did you mean '--versions'?"),
        (["trust", "--lst"], "unrecognized argument: --lst; did you mean '--list'?"),
        (["config", "path", "--jsn"], "unrecognized argument: --jsn; did you mean '--json'?"),
        (["list", "agents", "extra"], "unrecognized argument: extra"),
    ],
)
def test_unrecognized_arguments_use_one_wording_with_a_suggestion(
    arguments: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([*arguments, "--dry-run"] if arguments[0] == "cc" else arguments) == 2
    assert capsys.readouterr().err == f"prat: {message}\n"


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (
            ["config", "valdate"],
            (
                "unknown config command 'valdate'; did you mean 'validate'? "
                "(choose from path, init, validate)"
            ),
        ),
        (["config", "bogus"], "unknown config command 'bogus' (choose from path, init, validate)"),
        (["config"], "config requires a command (choose from path, init, validate)"),
    ],
)
def test_config_command_errors_name_the_command_and_the_choices(
    arguments: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(arguments) == 2
    assert capsys.readouterr().err == f"prat: {message}\n"


def test_unknown_selector_suggests_a_configured_workflow(
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = init_config(cwd=Path.cwd(), env=os.environ)
    path.write_text(
        'version=1\n[profiles.weekly]\nagent="codex"\n'
        '[workflows.nightly]\nsteps=[{name="a", profile="weekly"}]\n'
    )
    assert main(["nightyl", "hi", "--dry-run"]) == 2
    assert capsys.readouterr().err == "prat: unknown selector 'nightyl'; did you mean 'nightly'?\n"


@pytest.mark.parametrize(
    ("selector", "hint"),
    [
        ("doctr", "did you mean 'doctor'?"),
        ("confg", "did you mean 'config'?"),
        ("zzzz", "run 'prat list' to list selectors or 'prat --help' to list commands"),
    ],
)
def test_a_selector_typo_suggests_a_command_or_both_listings(
    selector: str, hint: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([selector]) == 2
    assert capsys.readouterr().err == f"prat: unknown selector {selector!r}; {hint}\n"


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["xc", "hi"], "unknown selector 'xc'; did you mean 'cx'?"),
        (
            ["completion", "zhs"],
            "unsupported shell 'zhs'; did you mean 'zsh'? (choose from bash, fish, zsh)",
        ),
    ],
)
def test_a_swapped_pair_of_letters_gets_a_near_match(
    arguments: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(arguments) == 2
    assert capsys.readouterr().err == f"prat: {message}\n"


@pytest.mark.parametrize("name", ["openhands", "oh", "iflow", "if"])
def test_removed_agent_selectors_say_when_they_were_removed(
    name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([name, "hi", "--dry-run", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == {
        "code": "invalid_arguments",
        "message": f"agent '{name}' was removed in 1.2.0; run 'prat list agents' to list choices",
    }


@pytest.mark.usefixtures("installed_agents")
def test_removed_agent_name_configured_as_a_profile_still_runs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = init_config(cwd=Path.cwd(), env=os.environ)
    path.write_text('version=1\n[profiles.iflow]\nagent="codex"\n')
    assert main(["iflow", "hi", "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["agent"] == "codex"


HELP_CONFIG = """
[profiles.weekly]
agent="codex"
prompt="Summarize ${topic} this week"

[workflows.ship]
steps=[{name="draft", profile="cx"}, {name="check", profile="weekly"}]
"""


def help_config(tmp_path: Path) -> Path:
    config = write_agent(tmp_path, "codex", "raise AssertionError('help launched the agent')")
    with config.open("a", encoding="utf-8") as stream:
        stream.write(HELP_CONFIG)
    return config


def weekly_page(config: Path) -> str:
    return (
        f"weekly: profile for codex, local ({config})\n"
        "parameters: topic\n"
        "\n"
        "SETTING     VALUE    ORIGIN\n"
        "timeout     3600     built-in default\n"
        "max_prompt  4 MiB    built-in default\n"
        "prompt      (below)  profiles.weekly (local)\n"
        "\n"
        "prompt:\n"
        "  Summarize ${topic} this week"
    )


def agent_page(selector: str) -> str:
    return (
        f"{agent_line(BY_SELECTOR[selector])}\n"
        "\n"
        "SETTING     VALUE  ORIGIN\n"
        "timeout     3600   built-in default\n"
        "max_prompt  4 MiB  built-in default"
    )


def run_option_flags(text: str) -> set[str]:
    section = text.split("run options:\n", 1)[1].split("\n\n", 1)[0]
    labels = [line[2:].split("  ", 1)[0] for line in section.splitlines() if line[2:3] == "-"]
    return {
        word.split("=", 1)[0].strip(",")
        for label in labels
        for word in label.split()
        if word.startswith("-")
    }


@pytest.mark.parametrize(
    "arguments", [["cc", "--help"], ["-h", "codex"], ["weekly", "-h", "--effort", "high", "x"]]
)
def test_selector_help_prints_its_header_and_the_run_options_its_agent_supports(
    arguments: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = help_config(tmp_path)
    selector = next(word for word in arguments if not word.startswith("-"))
    header = weekly_page(config) if selector == "weekly" else agent_page(selector)
    agent = BY_SELECTOR.get(selector, BY_NAME["codex"])
    options = run_options_text(supports=partial(supports_setting, agent))
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    assert main([*arguments, "--config", str(config)]) == 0
    assert capsys.readouterr().out == (
        f"{header}\n\nusage: prat [RUN_OPTIONS] {selector} [PROMPT | VALUE...] [-- NATIVE_ARGS]"
        f"\n\nrun options:\n{options}\n"
    )


@pytest.mark.parametrize("arguments", [["goose", "--help"], ["help", "goose"]])
def test_agent_help_lists_the_run_options_completion_offers_for_it(
    arguments: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(arguments) == 0
    assert run_option_flags(capsys.readouterr().out) == set(_run_flags(BY_NAME["goose"]))
    assert main(["cc", "--help"]) == 0
    assert "--effort" in run_option_flags(capsys.readouterr().out)


def test_workflow_help_lists_only_the_workflow_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = help_config(tmp_path)
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    assert main(["ship", "--help", "--config", str(config)]) == 0
    output = capsys.readouterr().out
    assert output.startswith(
        f"ship: workflow, local ({config})\n"
        "parameters: topic\n"
        "\n"
        "STEP   PROFILE  AFTER  OPTIONS\n"
        "draft  cx       -      -\n"
        "check  weekly   draft  -\n"
        "\n"
        "usage: prat [RUN_OPTIONS] ship [PROMPT | VALUE...]\n"
    )
    assert run_option_flags(output) == _WORKFLOW_FLAGS
    assert len(_WORKFLOW_FLAGS) == 13


def test_top_level_and_selector_help_share_the_run_option_section(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        main(["--help"])
    top = capsys.readouterr().out
    assert main(["cc", "--help"]) == 0
    selector = capsys.readouterr().out
    section = run_options_text()
    assert f"run options:\n{section}\n\nexamples:" in top
    claude = run_options_text(supports=partial(supports_setting, BY_NAME["claude"]))
    assert selector.endswith(f"run options:\n{claude}\n")
    assert run_option_flags(top) == _RUN_FLAG_NAMES


def test_run_option_descriptions_start_in_one_column() -> None:
    lines = run_options_text().splitlines()
    starts = {
        len(line) - len(line[2:].split("  ", 1)[1].lstrip()) for line in lines if line[2] == "-"
    }
    continuations = {len(line) - len(line.lstrip()) for line in lines if line[2] == " "}
    assert len(starts) == 1
    assert continuations <= starts
    assert {flag for option in _RUN_OPTIONS for flag in option.flags} == _RUN_FLAG_NAMES


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["clade", "--help"], "prat: unknown selector 'clade'; did you mean 'claude'?\n"),
        (
            ["iflow", "-h"],
            "prat: agent 'iflow' was removed in 1.2.0; run 'prat list agents' to list choices\n",
        ),
    ],
)
def test_unknown_selector_help_reports_the_selector_error(
    arguments: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(arguments) == 2
    assert capsys.readouterr().err == message


def test_help_after_the_native_boundary_stays_native(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = help_config(tmp_path)
    assert main(["cx", "x", "--config", str(config), "--dry-run", "--", "--help"]) == 2
    assert capsys.readouterr().err == (
        "prat: arguments after --: Codex native argument '--help': this option is controlled by "
        "prat; use a trusted executable wrapper for unsupported native arguments\n"
    )


@pytest.mark.parametrize("arguments", [["--prompt=--help", "cx"], ["cx", "--model=--help", "hi"]])
def test_help_as_a_flag_value_is_not_a_help_request(
    arguments: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = help_config(tmp_path)
    assert main([*arguments, "--config", str(config), "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["agent"] == "codex"


@pytest.mark.parametrize(
    "arguments",
    [
        ["--help"],
        ["help"],
        ["help", "config"],
        ["config", "--help"],
        ["help", "list"],
        ["help", "trust"],
        ["help", "doctor"],
        ["help", "completion"],
        ["help", "version"],
        ["help", "config", "init"],
    ],
)
def test_management_help_pages_share_one_layout(
    arguments: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    code, output = output_of(arguments, capsys)
    assert code == 0
    lines = output.splitlines()
    headings = [line for line in lines if line.endswith(":") and not line.startswith(" ")]
    assert headings[0] in {"commands:", "arguments:", "options:"}
    assert "positional arguments:" not in headings
    assert "{" not in "".join(line for line in lines if not line.startswith("  prat "))
    assert all(len(line) <= 100 for line in lines)
    entries = [re.match(r"  \S.*?\s{2,}(\S)", line) for line in lines]
    assert {entry.start(1) for entry in entries if entry is not None} == {28}


@pytest.mark.usefixtures("terminal_stderr")
def test_help_stays_plain_when_python_would_colour_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("PYTHON_COLORS", "1")
    usage = "usage: prat config [-h] [--config PATH] [--json] SUBCOMMAND ...\n"
    code, output = output_of(["help", "config"], capsys)
    assert (code, output.splitlines(keepends=True)[0]) == (0, usage)
    page = help_json(["help", "config"], capsys)
    assert page["usage"] == usage.removeprefix("usage: ").strip()


def test_top_level_help_lists_commands_before_options_without_a_brace_list(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, output = output_of(["help"], capsys)
    assert code == 0
    assert output.startswith(
        "usage: prat [-h] [--config PATH] [--json] [--version] COMMAND ...\n\n"
        "One-shot coding agents for scripts and pipes.\n\n"
        "commands:\n"
        "  list                      List profiles, workflows, templates and agents.\n"
    )
    assert output.index("\ncommands:\n") < output.index("\noptions:\n")
    assert output.index("\noptions:\n") < output.index("\nrun syntax:\n")
    code, config = output_of(["help", "config"], capsys)
    assert config.startswith("usage: prat config [-h] [--config PATH] [--json] SUBCOMMAND ...\n")
    assert "commands:\n  path                      Print the config files in effect" in config


def test_help_without_a_selector_prints_the_top_level_help(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["--model", "x", "--help"]) == 0
    output = capsys.readouterr().out
    assert output.startswith("usage: prat [-h] [--config PATH] [--json] [--version]")
    assert "  -h, --help                Show this help and exit." in output
    assert "  --version                 Show the version and exit." in output
    assert "profile, or workflow" in output
    assert "  prat cc -t rename --param old=foo --param new=bar\n" in output
    assert '  prat ship "add a --verbose flag"\n' in output
    assert '  prat cx --json --context - "summarize this diff" < change.diff\n' in output


@pytest.mark.parametrize("path", list(_COMMAND_EXAMPLES))
def test_management_help_has_a_description_and_an_example(
    path: tuple[str, ...], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as caught:
        main([*path, "--help"])
    assert caught.value.code == 0
    output = capsys.readouterr().out
    description = (
        _CONFIG_COMMAND_HELP if path[:1] == ("config",) and path[1:] else _MANAGEMENT_HELP
    )[path[-1]]
    assert output.startswith(f"usage: prat {' '.join(path)} [-h]")
    assert f"\n\n{description}\n\n" in output
    assert "\n  -h, --help" in output
    assert "Show this help and exit." in output
    examples = _COMMAND_EXAMPLES[path]
    heading = "example" if len(examples) == 1 else "examples"
    assert output.endswith("".join([f"\n{heading}:\n", *(f"  {line}\n" for line in examples)]))


def output_of(arguments: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    try:
        code = main(arguments)
    except SystemExit as caught:
        code = int(caught.code or 0)
    return code, capsys.readouterr().out


def test_version_command_matches_the_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    assert output_of(["version"], capsys) == output_of(["--version"], capsys)
    assert output_of(["version"], capsys) == (0, f"prat {__version__}\n")
    assert output_of(["version", "--json"], capsys) == output_of(["--version", "--json"], capsys)


@pytest.mark.parametrize(
    ("help_command", "help_flag"),
    [
        (["help"], ["--help"]),
        (["help", "cc"], ["cc", "--help"]),
        (["help", "weekly"], ["weekly", "--help"]),
        (["help", "ship"], ["ship", "--help"]),
        (["help", "list"], ["list", "--help"]),
        (["help", "config", "init"], ["config", "init", "--help"]),
        (["help", "help"], ["help", "--help"]),
    ],
)
def test_help_command_prints_the_same_page_as_the_help_flag(
    help_command: list[str],
    help_flag: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = ["--config", str(help_config(tmp_path))]
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    selector = help_flag[0] not in {"--help", "agents", "config", "help"}
    flag_page = output_of([*help_flag, *(config if selector else [])], capsys)
    assert flag_page[0] == 0
    assert flag_page[1].strip()
    assert output_of([*help_command, *(config if selector else [])], capsys) == flag_page


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["help", "bogus"], "unknown selector 'bogus'"),
        (["help", "clade"], "unknown selector 'clade'; did you mean 'claude'?"),
        (["help", "cc", "extra"], "unrecognized argument: extra"),
        (["help", "agents", "extra"], "unrecognized argument: extra"),
        (["help", "config", "bogus"], "unknown config command 'bogus'"),
    ],
)
def test_help_command_rejects_unknown_topics(
    arguments: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(arguments) == 2
    assert capsys.readouterr().err.startswith(f"prat: {message}")


LIST_CONFIG = """version=1
[defaults]
effort="medium"
[profiles.base]
agent="claude"
model="claude-opus-5"
[profiles.weekly]
extends="base"
effort="high"
[workflows.ship]
steps=[{name="plan", profile="base"}, {name="build", profile="weekly"}]
[templates.review]
prompt="Review ${path}"
"""


@pytest.fixture
def list_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config = tmp_path / "config-home/pratfall/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(LIST_CONFIG, encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "claude").write_text("#!/bin/sh\n", encoding="utf-8")
    (bin_dir / "claude").chmod(0o700)
    monkeypatch.setenv("PATH", str(bin_dir))
    return config


def test_list_prints_every_section_in_order(
    list_config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["list"]) == 0
    others = ", ".join(agent.name for agent in AGENTS if agent.name != "claude")
    assert capsys.readouterr().out == (
        "Profiles\n"
        "NAME    AGENT   EXTENDS  SETS                 FROM\n"
        "base    claude  -        model=claude-opus-5  global\n"
        "weekly  claude  base     effort=high          global\n"
        "\n"
        "Workflows\n"
        "NAME  STEPS        PARAMETERS  FROM\n"
        "ship  plan, build  -           global\n"
        "\n"
        "Templates\n"
        "NAME    PARAMETERS  FROM\n"
        "review  path        global\n"
        "\n"
        "Agents\n"
        "NAME    ALIASES\n"
        "claude  cc\n"
        f"not installed: {others}\n"
    )


def test_list_json_has_one_key_per_section(
    list_config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["list", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert list(result) == ["schema_version", "profiles", "workflows", "templates", "agents"]
    weekly = result["profiles"][1]
    assert (weekly["name"], weekly["extends"], weekly["source"]) == (
        "weekly",
        "base",
        str(list_config),
    )
    assert [agent["name"] for agent in result["agents"] if agent["installed"]] == ["claude"]
    assert main(["list", "profiles", "--json"]) == 0
    assert list(json.loads(capsys.readouterr().out)) == ["schema_version", "profiles"]


def test_profile_help_shows_where_each_value_came_from(
    list_config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["help", "weekly"]) == 0
    assert capsys.readouterr().out.split("\n\nusage:")[0] == (
        f"weekly: profile for claude, global ({list_config})\n"
        "extends: base\n"
        "\n"
        "SETTING     VALUE          ORIGIN\n"
        "model       claude-opus-5  profiles.base\n"
        "effort      high           profiles.weekly\n"
        "timeout     3600           built-in default\n"
        "max_prompt  4 MiB          built-in default"
    )


@pytest.mark.parametrize(
    "forms",
    [
        [["help", "--json"], ["--help", "--json"], ["--json", "-h"], ["--json", "help"]],
        [
            ["help", "weekly", "--json"],
            ["weekly", "--help", "--json"],
            ["--json", "help", "weekly"],
        ],
        [["help", "ship", "--json"], ["ship", "-h", "--json"], ["--json", "help", "ship"]],
        [["help", "cc", "--json"], ["cc", "--help", "--json", "--model", "m"]],
        [["help", "list", "--json"], ["list", "--help", "--json"], ["--json", "help", "list"]],
        [["help", "config", "init", "--json"], ["config", "init", "--help", "--json"]],
    ],
)
def test_every_help_form_with_json_prints_the_same_object(
    forms: list[list[str]],
    list_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    outputs = [output_of(form, capsys) for form in forms]
    assert outputs == [outputs[0]] * len(forms)
    assert outputs[0][0] == 0
    assert json.loads(outputs[0][1])["schema_version"] == 1


def help_json(arguments: list[str], capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    assert main([*arguments, "--json"]) == 0
    result: dict[str, object] = json.loads(capsys.readouterr().out)
    return result


def list_record(section: str, name: str, capsys: pytest.CaptureFixture[str]) -> object:
    records = help_json(["list", section], capsys)[section]
    assert isinstance(records, list)
    return next(record for record in records if record["name"] == name)


def test_profile_help_json_has_its_list_record_settings_and_run_options(
    list_config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    page = help_json(["help", "weekly"], capsys)
    assert {key: page[key] for key in ("kind", "name", "usage", "settings")} == {
        "kind": "profile",
        "name": "weekly",
        "usage": "prat [RUN_OPTIONS] weekly [PROMPT | VALUE...] [-- NATIVE_ARGS]",
        "settings": [
            {"name": "model", "value": "claude-opus-5", "origin": "profiles.base"},
            {"name": "effort", "value": "high", "origin": "profiles.weekly"},
            {"name": "timeout", "value": 3600.0, "origin": "built-in default"},
            {"name": "max_prompt", "value": 4194304, "origin": "built-in default"},
        ],
    }
    assert page["entry"] == list_record("profiles", "weekly", capsys)
    assert isinstance(page["run_options"], list)
    assert [option["flags"] for option in page["run_options"]] == [
        list(option.flags) for option in _RUN_OPTIONS
    ]
    assert page["run_options"][7] == {
        "flags": ["--model"],
        "metavar": "MODEL",
        "setting": "model",
        "supported": True,
        "description": "Override the profile model.",
    }


def test_workflow_help_json_lists_only_the_workflow_options(
    list_config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    page = help_json(["help", "ship"], capsys)
    assert (page["kind"], page["settings"], page["usage"]) == (
        "workflow",
        None,
        "prat [RUN_OPTIONS] ship [PROMPT | VALUE...]",
    )
    assert page["entry"] == list_record("workflows", "ship", capsys)
    assert isinstance(page["run_options"], list)
    assert len(page["run_options"]) == 11
    assert {flag for option in page["run_options"] for flag in option["flags"]} == _WORKFLOW_FLAGS
    assert {option["supported"] for option in page["run_options"]} == {True}
    assert page["run_options"][1] == {
        "flags": ["-f", "--file"],
        "metavar": "PATH",
        "setting": None,
        "supported": True,
        "description": "Read the prompt from a UTF-8 file; use - for stdin.",
    }


def test_agent_help_json_marks_the_options_its_agent_rejects(
    list_config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    page = help_json(["help", "cc"], capsys)
    assert (page["kind"], page["name"]) == ("agent", "cc")
    assert page["entry"] == list_record("agents", "claude", capsys)
    assert page["settings"] == [
        {"name": "effort", "value": "medium", "origin": "defaults"},
        {"name": "timeout", "value": 3600.0, "origin": "built-in default"},
        {"name": "max_prompt", "value": 4194304, "origin": "built-in default"},
    ]
    assert isinstance(page["run_options"], list)
    rejected = [option["flags"] for option in page["run_options"] if not option["supported"]]
    assert rejected == [["--attachment"]]
    assert page["run_options"][11]["flags"] == ["--fast", "--no-fast"]
    assert page["run_options"][11]["setting"] == "fast"


def test_top_level_help_json_lists_commands_and_every_run_option(
    capsys: pytest.CaptureFixture[str],
) -> None:
    page = help_json(["help"], capsys)
    assert page["kind"] == "prat"
    assert page["usage"] == "prat [-h] [--config PATH] [--json] [--version] COMMAND ..."
    assert page["commands"] == [
        {"name": name, "description": description} for name, description in _MANAGEMENT_HELP.items()
    ]
    assert isinstance(page["run_options"], list)
    assert len(page["run_options"]) == len(_RUN_OPTIONS)
    assert {option["supported"] for option in page["run_options"]} == {True}
    assert page["run_options"][0]["metavar"] == "TEXT"


@pytest.mark.parametrize(
    ("command", "description"),
    [
        (
            "init",
            (
                "Create the config at PATH instead of the global config file "
                "(relative to invocation cwd)."
            ),
        ),
        (
            "validate",
            "Merge PATH over global config instead of .pratfile (relative to invocation cwd).",
        ),
    ],
)
def test_config_init_help_says_config_names_the_file_to_create(
    capsys: pytest.CaptureFixture[str], command: str, description: str
) -> None:
    page = help_json(["help", "config", command], capsys)
    assert isinstance(page["options"], list)
    assert {"flags": ["--config"], "metavar": "PATH", "description": description} in page["options"]
    with pytest.raises(SystemExit):
        main(["config", command, "--help"])
    assert " ".join(capsys.readouterr().out.split()).count(description) == 1


def test_command_help_json_describes_options_and_arguments(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert help_json(["help", "list"], capsys) == {
        "schema_version": 1,
        "kind": "command",
        "name": "list",
        "description": "List profiles, workflows, templates and agents.",
        "usage": "prat list [-h] [--config PATH] [--json] [SECTION]",
        "options": [
            {"flags": ["-h", "--help"], "metavar": None, "description": "Show this help and exit."},
            {
                "flags": ["--config"],
                "metavar": "PATH",
                "description": (
                    "Merge PATH over global config instead of .pratfile "
                    "(relative to invocation cwd)."
                ),
            },
            {
                "flags": ["--json"],
                "metavar": None,
                "description": "Print a JSON management result.",
            },
        ],
        "arguments": [
            {
                "name": "SECTION",
                "choices": ["profiles", "workflows", "templates", "agents"],
                "description": "profiles, workflows, templates or agents; default: every section.",
            }
        ],
    }
    config = help_json(["help", "config"], capsys)
    assert config["arguments"] == [
        {"name": "SUBCOMMAND", "choices": ["path", "init", "validate"], "description": None}
    ]
    init = help_json(["help", "config", "init"], capsys)
    assert (init["name"], init["arguments"]) == ("config init", [])
    completion = help_json(["help", "completion"], capsys)
    assert isinstance(completion["arguments"], list)
    assert completion["arguments"][0]["choices"] == ["bash", "fish", "zsh"]


def test_help_command_help_names_its_json_flag(capsys: pytest.CaptureFixture[str]) -> None:
    code, output = output_of(["help", "--help"], capsys)
    assert code == 0
    assert output.startswith(
        "usage: prat help [-h] [--config PATH] [--json] [SELECTOR|COMMAND ...]"
    )
    assert "  --json                    Print the help page as one JSON object.\n" in output


@pytest.mark.parametrize(
    ("forms", "message"),
    [
        (
            [
                ["help", "bogus", "--json"],
                ["bogus", "--help", "--json"],
                ["--json", "help", "bogus"],
            ],
            "unknown selector 'bogus'; run 'prat list' to list selectors or 'prat --help' to list commands",
        ),
        (
            [["help", "config", "bogus", "--json"], ["config", "bogus", "--help", "--json"]],
            "unknown config command 'bogus' (choose from path, init, validate)",
        ),
    ],
)
def test_help_json_for_an_unknown_topic_is_the_error_object(
    forms: list[list[str]], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    for form in forms:
        assert main(form) == 2
        assert json.loads(capsys.readouterr().out) == {
            "schema_version": 1,
            "status": "error",
            "exit_code": 2,
            "error": {"code": "invalid_arguments", "message": message},
        }


SHADOW_CONFIG = """version=1
[profiles.goose]
agent="codex"
[profiles.weekly]
agent="claude"
effort="high"
[profiles.wf-base]
extends="goose"
[profiles.dr]
agent="claude"
[profiles.list]
agent="claude"
"""


@pytest.fixture
def shadow_config(tmp_path: Path) -> tuple[Path, list[str]]:
    config = tmp_path / "config-home/pratfall/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(SHADOW_CONFIG, encoding="utf-8")
    return config, [
        f"{config}: profiles.goose is shadowed by the built-in agent 'goose'; rename it",
        (
            f"{config}: profiles.dr is shadowed by the alias 'dr' of the built-in agent 'droid'; "
            "rename it"
        ),
        f"{config}: profiles.list is shadowed by the command 'list'; rename it",
    ]


@pytest.mark.usefixtures("installed_agents")
def test_other_profiles_run_with_one_warning_per_shadowed_entry(
    shadow_config: tuple[Path, list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    _, collisions = shadow_config
    assert main(["weekly", "--dry-run", "hi"]) == 0
    output = capsys.readouterr()
    assert output.out.startswith("command: claude -p --output-format json --effort high\n")
    assert output.err == "".join(f"prat: warning: {collision}\n" for collision in collisions)


@pytest.mark.parametrize(
    ("selector", "warned", "error"),
    [
        ("goose", [1, 2], 0),
        ("dr", [0, 2], 1),
        ("wf-base", [0, 1, 2], None),
    ],
)
def test_selecting_a_shadowed_name_fails_instead_of_running_the_built_in(
    selector: str,
    warned: list[int],
    error: int | None,
    shadow_config: tuple[Path, list[str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, collisions = shadow_config
    message = (
        collisions[error]
        if error is not None
        else f"{config}: profiles.wf-base.extends: profiles.goose is shadowed by the built-in "
        "agent 'goose'; rename it"
    )
    assert main([selector, "--dry-run", "hi"]) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.splitlines() == [
        *(f"prat: warning: {collisions[index]}" for index in warned),
        f"prat: {message}",
    ]


def test_help_for_a_shadowed_name_reports_the_collision(
    shadow_config: tuple[Path, list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    _, collisions = shadow_config
    assert main(["help", "goose"]) == 2
    assert capsys.readouterr().err == f"prat: {collisions[0]}\n"
    assert main(["goose", "--help", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == {
        "code": "invalid_config",
        "message": collisions[0],
    }


def test_list_runs_the_command_and_leaves_out_shadowed_profiles(
    shadow_config: tuple[Path, list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    _, collisions = shadow_config
    assert main(["list", "profiles"]) == 0
    output = capsys.readouterr()
    assert output.out == (
        "NAME     AGENT   EXTENDS  SETS         FROM\n"
        "weekly   claude  -        effort=high  global\n"
        "wf-base  -       goose    -            global (broken; prat config validate)\n"
    )
    assert output.err == "".join(f"prat: warning: {collision}\n" for collision in collisions)


def test_config_validate_reports_every_collision_and_dependent_as_an_error(
    shadow_config: tuple[Path, list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    config, collisions = shadow_config
    problems = [
        *collisions,
        (
            f"{config}: profiles.wf-base.extends: profiles.goose is shadowed by the built-in agent "
            "'goose'; rename it"
        ),
    ]
    assert main(["config", "validate"]) == 2
    assert capsys.readouterr() == ("", "".join(f"prat: {problem}\n" for problem in problems))
    assert main(["config", "validate", "--json"]) == 2
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "status": "error",
        "exit_code": 2,
        "error": {"code": "invalid_config", "message": "; ".join(problems)},
        "valid": False,
        "files": [
            {
                "scope": "global",
                "path": str(config),
                "exists": True,
                "loaded": True,
                "trusted": None,
            }
        ],
        "problems": [{"code": "invalid_config", "message": text} for text in problems],
        "notes": [],
    }


@pytest.mark.parametrize(
    ("case", "fragment", "trusted"),
    [
        ("malformed", "agnt", [None]),
        ("untrusted", "is not trusted", [None, False]),
        ("unreadable", "not a regular file", [None, None]),
    ],
)
@pytest.mark.usefixtures("real_trust")
def test_config_validate_json_reports_a_load_failure_as_one_problem_with_the_files(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    case: str,
    fragment: str,
    trusted: list[bool | None],
) -> None:
    init_config(cwd=Path.cwd(), env=os.environ).write_text(
        'version=1\n[profiles.x]\nagnt="claude"\n' if case == "malformed" else "version=1\n"
    )
    if case == "untrusted":
        (tmp_path / ".pratfile").write_text("version=1\n")
    flags = ["--config", str(tmp_path)] if case == "unreadable" else []
    assert main(["config", "validate", *flags]) == 2
    message = capsys.readouterr().err.removeprefix("prat: ").removesuffix("\n")
    assert main(["config", "path", *flags, "--json"]) == 0
    files = json.loads(capsys.readouterr().out)["files"]
    assert main(["config", "validate", *flags, "--json"]) == 2
    assert json.loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "status": "error",
        "exit_code": 2,
        "error": {"code": "invalid_config", "message": message},
        "valid": False,
        "files": files,
        "problems": [{"code": "invalid_config", "message": message}],
        "notes": [],
    }
    assert fragment in message
    assert [file["trusted"] for file in files] == trusted


@pytest.mark.usefixtures("real_trust")
def test_config_validate_json_gives_the_plain_error_when_the_config_files_cannot_be_located(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = tmp_path / "state-home/pratfall/trusted.json"
    store.parent.mkdir(parents=True)
    store.write_text("{bad")
    (tmp_path / ".pratfile").write_text("version=1\n")
    assert main(["config", "path", "--json"]) == 2
    located = capsys.readouterr().out
    assert main(["config", "validate", "--json"]) == 2
    output = capsys.readouterr().out
    assert output == located
    assert json.loads(output)["error"]["message"].startswith(f"{store}: invalid trust store")


@pytest.fixture
def replaced_config(tmp_path: Path) -> list[str]:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text(
        'version=1\n[profiles.review]\nagent="claude"\n[profiles.other]\nagent="claude"\n'
        '[templates.t]\nprompt="global $input"\n',
        encoding="utf-8",
    )
    local = tmp_path / ".pratfile"
    local.write_text(
        'version=1\n[profiles.review]\nagent="codex"\n[profiles.kid]\nextends="review"\n'
        '[templates.t]\nprompt="local $input"\n',
        encoding="utf-8",
    )
    return [
        f"{local}: profile 'review' replaces the profile from {global_path}",
        f"{local}: template 't' replaces the template from {global_path}",
    ]


@pytest.mark.parametrize(
    ("arguments", "warned"),
    [
        (["cc", "--dry-run", "hi"], []),
        (["other", "--dry-run", "hi"], []),
        (["list", "profiles"], []),
        (["doctor"], []),
        (["help", "review"], []),
        (["review", "--dry-run", "hi"], [0]),
        (["kid", "--dry-run", "hi"], [0]),
        (["cc", "-t", "t", "--dry-run", "x"], [1]),
    ],
)
@pytest.mark.usefixtures("installed_agents")
def test_a_replace_warning_prints_only_on_runs_that_use_the_replaced_name(
    replaced_config: list[str],
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    warned: list[int],
) -> None:
    assert main(arguments) == 0
    assert capsys.readouterr().err == "".join(
        f"prat: warning: {replaced_config[index]}\n" for index in warned
    )


def test_config_validate_prints_replacements_as_notes(
    replaced_config: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["config", "validate"]) == 0
    assert capsys.readouterr().err == "".join(f"prat: note: {note}\n" for note in replaced_config)
    assert main(["config", "validate", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["notes"] == replaced_config


def test_config_validate_notes_an_opencode_profile_that_opencode_2_would_refuse(
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = init_config(cwd=Path.cwd(), env=os.environ)
    path.write_text(
        'version=1\n[profiles.open]\nagent="opencode"\neffort="high"\n'
        '[profiles.ok]\nagent="opencode"\nmodel="p/m"\neffort="high"\n'
    )
    note = (
        f"OpenCode 2 would refuse profile 'open': {path}: profiles.open.effort: OpenCode 2 "
        "selects effort as a model variant; set --model or model"
    )
    assert main(["config", "validate"]) == 0
    assert capsys.readouterr().err == f"prat: note: {note}\n"
    assert main(["config", "validate", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["notes"] == [note]


BROKEN_PROFILES = """version=1
[profiles.good]
agent="claude"
[profiles.orphan]
extends="missing"
[profiles.bad]
agent="codex"
max_turns=5
[profiles.child]
extends="bad"
[profiles.fastgem]
agent="gemini"
fast=true
[workflows.uses-bad]
steps=[{name="a", profile="good"}, {name="b", profile="bad"}]
[workflows.uses-orphan]
steps=[{name="a", profile="good"}, {name="b", profile="orphan"}]
[workflows.ghost]
steps=[{name="a", profile="nope"}]
"""


@pytest.fixture
def broken_config(tmp_path: Path) -> Path:
    config = tmp_path / "config-home/pratfall/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(BROKEN_PROFILES, encoding="utf-8")
    return config


@pytest.mark.usefixtures("installed_agents")
def test_a_broken_profile_leaves_other_commands_running(
    broken_config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["good", "--dry-run", "hi"]) == 0
    assert capsys.readouterr().out.startswith("command: claude -p --output-format json\n")
    assert main(["list", "profiles"]) == 0
    assert [line.split()[0] for line in capsys.readouterr().out.splitlines()] == [
        "NAME",
        "bad",
        "child",
        "fastgem",
        "good",
        "orphan",
    ]
    assert main(["doctor"]) == 2
    doctor = capsys.readouterr().out.splitlines()
    assert f"Agents: {len(AGENTS)} installed" in doctor
    assert doctor[-1] == "5 problems found"
    assert main(["help", "good"]) == 0


@pytest.mark.parametrize(
    ("selector", "message"),
    [
        ("bad", "{config}: profiles.bad.max_turns: Codex does not support a turn limit"),
        (
            "child",
            (
                "{config}: profiles.bad.max_turns (selector 'child'): "
                "Codex does not support a turn limit"
            ),
        ),
        ("orphan", "{config}: profiles.orphan.extends: unknown profile 'missing'"),
        (
            "ghost",
            (
                "{config}: workflows.ghost.steps[0].profile: unknown selector 'nope'; "
                "run 'prat list' to list choices"
            ),
        ),
        (
            "uses-bad",
            (
                "workflow 'uses-bad' cannot start: step 'b': "
                "{config}: profiles.bad.max_turns: Codex does not support a turn limit"
            ),
        ),
        (
            "uses-orphan",
            (
                "workflow 'uses-orphan' cannot start: step 'b': "
                "{config}: profiles.orphan.extends: unknown profile 'missing'"
            ),
        ),
    ],
)
@pytest.mark.usefixtures("installed_agents")
def test_a_broken_profile_fails_the_run_that_uses_it(
    broken_config: Path, capsys: pytest.CaptureFixture[str], selector: str, message: str
) -> None:
    assert main([selector, "--dry-run", "hi"]) == 2
    assert capsys.readouterr().err == f"prat: {message.format(config=broken_config)}\n"


@pytest.mark.parametrize(
    ("selector", "problem"),
    [("bad", "profiles.bad."), ("orphan", "profiles.orphan."), ("ghost", "workflows.ghost.")],
)
def test_help_for_a_broken_profile_or_workflow_reports_its_problem(
    broken_config: Path, capsys: pytest.CaptureFixture[str], selector: str, problem: str
) -> None:
    assert main(["help", selector]) == 2
    assert capsys.readouterr().err.startswith(f"prat: {broken_config}: {problem}")
    assert main(["help", selector, "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["message"].startswith(
        f"{broken_config}: {problem}"
    )


def test_config_validate_reports_every_problem_in_file_order(
    broken_config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    problems = [
        f"{broken_config}: profiles.orphan.extends: unknown profile 'missing'",
        f"{broken_config}: profiles.bad.max_turns: Codex does not support a turn limit",
        (
            f"{broken_config}: profiles.bad.max_turns (selector 'child'): "
            "Codex does not support a turn limit"
        ),
        f"{broken_config}: profiles.fastgem.fast: Gemini does not support a fast-mode override",
        (
            f"{broken_config}: workflows.ghost.steps[0].profile: unknown selector 'nope'; "
            "run 'prat list' to list choices"
        ),
    ]
    assert main(["config", "validate"]) == 2
    assert capsys.readouterr() == ("", "".join(f"prat: {problem}\n" for problem in problems))
    assert main(["config", "validate", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["problems"] == [
        {"code": "invalid_config", "message": problem} for problem in problems
    ]


@pytest.mark.usefixtures("installed_agents")
def test_doctor_reports_the_collisions_as_problems(
    shadow_config: tuple[Path, list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    _, collisions = shadow_config
    assert main(["config", "validate"]) == 2
    problems = [line.removeprefix("prat: ") for line in capsys.readouterr().err.splitlines()]
    assert set(collisions) <= set(problems)
    assert main(["doctor"]) == 2
    captured = capsys.readouterr()
    assert captured.out.splitlines()[2 : 3 + len(problems)] == [*problems, ""]
    assert captured.err == ""


def test_completion_prints_no_collision_warning(
    shadow_config: tuple[Path, list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["__complete", "we"]) == 0
    output = capsys.readouterr()
    assert output.out.splitlines() == ["words", "weekly\tprofile: claude"]
    assert output.err == ""


def test_list_rejects_an_unknown_section_with_a_suggestion(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["list", "profils"]) == 2
    assert capsys.readouterr().err == (
        "prat: unknown section 'profils'; did you mean 'profiles'? "
        "(choose from profiles, workflows, templates, agents)\n"
    )
    assert main(["list", "bogus", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == {
        "code": "invalid_arguments",
        "message": "unknown section 'bogus' (choose from profiles, workflows, templates, agents)",
    }


@pytest.mark.parametrize("command", ["agents", "profiles", "templates", "workflows"])
def test_removed_listing_commands_name_their_replacement(
    command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([command]) == 2
    assert capsys.readouterr().err == (
        f"prat: 'prat {command}' was removed in 1.3.0; run 'prat list {command}'\n"
    )


@pytest.mark.usefixtures("installed_agents")
def test_profile_named_after_a_removed_command_runs(capsys: pytest.CaptureFixture[str]) -> None:
    path = init_config(cwd=Path.cwd(), env=os.environ)
    path.write_text('version=1\n[profiles.agents]\nagent="codex"\n', encoding="utf-8")
    assert main(["agents", "hi", "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["profile"] == "agents"


def test_list_fails_on_a_config_that_does_not_load(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "broken.toml"
    path.write_text("version=1\n[profiles.p]\n", encoding="utf-8")
    assert main(["list", "--config", str(path)]) == 2
    assert capsys.readouterr().err.startswith(f"prat: {path}: profiles.p")


def test_list_cuts_sets_with_an_ellipsis_only_on_a_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        'version=1\n[profiles.busy]\nagent="claude"\nmodel="claude-opus-5"\neffort="high"\n'
        'timeout=900\nmax_turns=8\nmax_budget_usd=2.5\nnotify_method="bel"\n'
        '[profiles.wide]\nagent="codex"\nmodel="週報モデル"\n',
        encoding="utf-8",
    )
    sets = (
        "model=claude-opus-5 effort=high timeout=900 max_budget_usd=2.5 max_turns=8 "
        "notify_method=bel"
    )
    monkeypatch.setenv("COLUMNS", "60")
    assert main(["list", "profiles", "--config", str(path)]) == 0
    assert capsys.readouterr().out.splitlines()[1] == f"busy  claude  -        {sets}  local"
    monkeypatch.setattr(dispatch_module, "_stdout_is_tty", lambda: True)
    assert main(["list", "profiles", "--config", str(path)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [display_width(line) for line in lines] == [59, 60, 60]
    assert lines[1] == f"busy  claude  -        {sets[:29]}…  local"
    assert lines[2] == f"wide  codex   -        model=週報モデル{' ' * 16}local"


def test_list_overflows_rather_than_cut_sets_below_twenty_cells(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    long_name = "n" * 40
    path = tmp_path / "config.toml"
    path.write_text(
        f'version=1\n[profiles.{long_name}]\nagent="claude"\nmodel="claude-opus-5"\n'
        'effort="high"\ntimeout=900\nmax_turns=8\nmax_budget_usd=2.5\nnotify_method="bel"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(dispatch_module, "_stdout_is_tty", lambda: True)
    for columns in ("60", "30"):
        monkeypatch.setenv("COLUMNS", columns)
        assert main(["list", "profiles", "--config", str(path)]) == 0
        assert capsys.readouterr().out.splitlines()[1] == (
            f"{long_name}  claude  -        model=claude-opus-5…  local"
        )


def test_dry_run_fails_like_the_launch_when_the_agent_is_not_installed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["gemini", "--dry-run", "hi"]) == 127
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "prat: executable 'gemini' was not found\n")
    assert main(["gemini", "--dry-run", "--json", "hi"]) == 127
    assert json.loads(capsys.readouterr().out)["error"] == {
        "code": "executable_not_found",
        "message": "executable 'gemini' was not found",
    }


@pytest.mark.usefixtures("installed_agents")
def test_dry_run_prints_the_command_when_the_agent_is_installed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["gemini", "--dry-run", "hi"]) == 0
    assert capsys.readouterr().out.startswith("command: gemini --output-format json --prompt=hi\n")


@pytest.mark.parametrize(("mode", "exit_code"), [(0o755, 0), (0o644, 126)])
def test_dry_run_finds_the_agent_on_the_path_its_profile_sets(
    mode: int, exit_code: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bin_dir = tmp_path / "agent-bin"
    bin_dir.mkdir()
    (bin_dir / "gemini").write_text("#!/bin/sh\nexit 97\n")
    (bin_dir / "gemini").chmod(mode)
    config = tmp_path / "local.toml"
    config.write_text(
        f'version=1\n[profiles.local]\nagent="gemini"\nenv = {{ PATH = "{bin_dir}" }}\n',
        encoding="utf-8",
    )
    assert main(["local", "--dry-run", "--config", str(config), "hi"]) == exit_code
    captured = capsys.readouterr()
    if exit_code == 0:
        assert captured.out.startswith("command: gemini --output-format json --prompt=hi\n")
    else:
        assert captured.err == "prat: executable 'gemini' cannot be executed\n"


def test_config_and_trust_text_output_escapes_control_characters_while_json_stays_raw(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dirty = tmp_path / "dir\x1b[31m"
    dirty.mkdir()
    config = dirty / "config.toml"

    assert main(["config", "init", "--config", str(config)]) == 0
    assert "\\x1b[31m" in capsys.readouterr().out
    assert main(["config", "validate", "--config", str(config)]) == 0
    assert "\\x1b[31m" in capsys.readouterr().out

    assert main(["trust", str(dirty)]) == 0
    assert "\\x1b[31m" in capsys.readouterr().out
    assert main(["trust", "--list"]) == 0
    assert "\\x1b[31m" in capsys.readouterr().out
    assert main(["trust", "--list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["directories"][0]["path"] == str(dirty.resolve())
    assert main(["trust", "--revoke", str(dirty)]) == 0
    assert "\\x1b[31m" in capsys.readouterr().out


def test_help_json_internal_failure_emits_json_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_args: object) -> int:
        raise RuntimeError("boom")

    monkeypatch.setattr(dispatch_module, "_show_help", boom)
    assert main(["claude", "--help", "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["error"]["code"] == "internal_error"
    assert "RuntimeError: boom" in payload["error"]["message"]


def test_help_request_uses_last_repeated_config_flag() -> None:
    request = help_request(["work", "--config", "first.toml", "--config", "second.toml", "--help"])
    assert request is not None
    assert request.config == "second.toml"


def test_workflow_refusal_skips_when_config_flag_has_no_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_selector(["wf", "--model", "x", "--config"]) == (None, None)
    config = tmp_path / "config-home/pratfall/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        'version = 1\n[workflows.wf]\n[[workflows.wf.steps]]\nname = "a"\nselector = "cx"\n',
        encoding="utf-8",
    )
    assert main(["wf", "--model", "x", "--config"]) == 2
    assert "--config" in capsys.readouterr().err


def test_stderr_is_tty_handles_stream_without_isatty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stderr", object())
    assert presentation_module._stderr_is_tty() is False


def test_management_json_internal_failure_emits_json_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_args: object) -> int:
        raise RuntimeError("boom")

    monkeypatch.setattr(dispatch_module, "_dispatch", boom)
    assert main(["list", "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["schema_version"] == 1
    assert payload["status"] == "error"
    assert payload["exit_code"] == 1
    assert payload["error"]["code"] == "internal_error"
    assert "RuntimeError: boom" in payload["error"]["message"]


def test_management_text_internal_failure_prints_diagnostic(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_args: object) -> int:
        raise RuntimeError("boom")

    monkeypatch.setattr(dispatch_module, "_dispatch", boom)
    assert main(["list"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "RuntimeError: boom" in captured.err


def test_management_json_internal_failure_after_emit_does_not_emit_second_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def emit_then_boom(
        _args: object,
        _cwd: object,
        _environ: object,
        latch: presentation_module._StdoutLatch | None = None,
    ) -> int:
        presentation_module._emit({"ok": True}, [], json_mode=True, latch=latch)
        raise RuntimeError("after emit")

    monkeypatch.setattr(dispatch_module, "_dispatch", emit_then_boom)
    assert main(["list", "--json"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"schema_version": 1, "ok": True}
    assert "RuntimeError: after emit" in captured.err


def test_emit_config_warnings_skips_silencing_stderr_for_progress_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    silenced: list[str] = []
    monkeypatch.setattr(presentation_module, "_silence_broken_stream", silenced.append)
    diagnostics = presentation_module._ProgressDiagnostics()

    def boom(_self: object) -> None:
        raise OSError("broken")

    monkeypatch.setattr(presentation_module._ProgressDiagnostics, "open", boom)
    config = Config(path=tmp_path / "config.toml", warnings=("shadowed",))
    with pytest.raises(PratError, match="cannot write config warnings"):
        presentation_module._emit_config_warnings(config, diagnostics, {}, stderr_is_tty=False)
    assert silenced == []
    assert diagnostics.failed is True


def test_emit_config_warnings_maps_stderr_attribute_error_to_output_io_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stderr", object())
    diagnostics = presentation_module._StreamDiagnostics()
    config = Config(path=tmp_path / "config.toml", warnings=("shadowed",))
    with pytest.raises(PratError, match="cannot write config warnings") as caught:
        presentation_module._emit_config_warnings(config, diagnostics, {}, stderr_is_tty=False)
    assert caught.value.code == "output_io_error"


def test_silenced_broken_stream_closes_without_resource_warning_at_exit() -> None:
    script = (
        "import io, sys\n"
        "from pratfall.cli import presentation\n"
        "sys.stderr = io.StringIO()\n"
        "presentation._silence_broken_stream('stderr')\n"
        "assert 'stderr' in presentation._DEVNULL_STREAMS\n"
    )
    completed = subprocess.run(
        [sys.executable, "-W", "error::ResourceWarning", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "ResourceWarning" not in completed.stderr
