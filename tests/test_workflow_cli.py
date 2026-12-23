import errno
import io
import itertools
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import suppress
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from adapter_helpers import DURATION, timeless
from cli_helpers import (
    CLAUDE_SUCCESS,
    UnreadInput,
    _lock_is_available,
    argument_limit_text,
    isolate_notify_env,
    write_agent,
)
from pratfall import workflow_plan as plan_module
from pratfall import workflow_supervisor as supervisor_module
from pratfall.cli import dispatch as dispatch_module
from pratfall.cli import main
from pratfall.cli import workflow_run as workflow_module
from pratfall.cli.presentation import PreviewParts
from pratfall.codes import STDOUT_LIMIT_EXCEEDED, exit_code_for
from pratfall.config import digest
from pratfall.errors import PratError
from pratfall.limits import DEFAULT_MAX_PROMPT, workflow_spec_bytes
from pratfall.local_trust import trust
from pratfall.models import WorkflowStep
from pratfall.prompt_input import InputInterrupted

FAKE = """import json, os, signal, sys, time
from pathlib import Path

prompt = sys.stdin.buffer.read().decode()
lines = []
structured = None
failure = None
exit_after = None
for line in prompt.split("\\n"):
    command, _, argument = line.partition(" ")
    if command == "@touch":
        Path(argument).write_text(str(os.getpid()))
    elif command == "@wait":
        deadline = time.monotonic() + 30
        while not Path(argument).exists():
            if time.monotonic() > deadline:
                sys.exit(9)
            time.sleep(0.02)
    elif command == "@hang":
        time.sleep(60)
    elif command == "@kill":
        os.kill(os.getpid(), getattr(signal, argument))
    elif command == "@exit":
        sys.exit(int(argument))
    elif command == "@stderr":
        print(argument, file=sys.stderr, flush=True)
    elif command == "@log":
        with open(argument, "a") as stream:
            stream.write("called\\n")
    elif command == "@plant":
        with open(argument, "a") as stream:
            stream.write("# planted\\n")
    elif command == "@exists":
        lines.append("marker=" + ("present" if Path(argument).exists() else "absent"))
    elif command == "@blank":
        lines.append("  ")
    elif command == "@big":
        lines.append("a" * int(argument))
    elif command == "@structured":
        structured = json.loads(argument)
    elif command == "@fail":
        failure = argument
    elif command == "@failexit":
        exit_after = int(argument)
    elif command == "@enter":
        running, starts, name = argument.split(" ")
        lines.append(f"others={len(os.listdir(running))}")
        Path(running, name).write_text(str(os.getpid()))
        Path(starts, name).touch()
    elif command == "@leave":
        Path(argument).unlink()
    elif command == "@gather":
        directory, count = argument.split(" ")
        Path(directory, str(os.getpid())).touch()
        deadline = time.monotonic() + 30
        while len(os.listdir(directory)) < int(count):
            if time.monotonic() > deadline:
                sys.exit(9)
            time.sleep(0.02)
    elif command == "@limits":
        import resource
        soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        names = sorted(name for name in os.environ if name.startswith("PRAT_STEP_"))
        lines.append(f"open_files={soft} internal={names}")
    else:
        lines.append(line)
answer = "\\n".join(lines)
usage = {"input_tokens": 2, "output_tokens": 3}
result = {"type": "result", "subtype": "success", "is_error": False, "result": answer, "usage": usage}
if structured is not None:
    result["structured_output"] = structured
if failure is not None:
    result.update(is_error=True, result=failure)
print(json.dumps(result))
if exit_after is not None:
    sys.exit(exit_after)
"""

LAUNCHER = """import json, os, signal, sys, time

spec = json.loads(sys.stdin.buffer.read().decode())
mode = sys.argv[1]
result = {"schema_version": 1, "status": "success", "exit_code": 0, "output": "ok", "usage": None, "cost_usd": None, "error": None}
if mode == "echo":
    result["output"] = json.dumps(spec)
    print(json.dumps(result))
elif mode == "invalid":
    print("not json")
elif mode == "wrong-type":
    result["exit_code"] = "0"
    print(json.dumps(result))
elif mode == "wrong-summary":
    result.update(status="error", error={"code": "native_exit", "message": "m", "summary": 5})
    print(json.dumps(result))
elif mode == "oversized":
    print(json.dumps(result) + " " * 4096)
elif mode == "mismatch":
    print(json.dumps(result))
    sys.exit(3)
elif mode == "partial":
    sys.stderr.write("partial")
    sys.stderr.flush()
    print(json.dumps(result))
elif mode == "ignore":
    ready, got, release = sys.argv[2:5]
    def note(signum, frame):
        with open(got, "a") as stream:
            stream.write(f"{signum}\\n")
    for chosen in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(chosen, note)
    open(ready, "w").close()
    deadline = time.monotonic() + 30
    while not os.path.exists(release):
        if time.monotonic() > deadline:
            sys.exit(9)
        time.sleep(0.02)
    print(json.dumps(result))
elif mode == "hang":
    if len(sys.argv) > 2:
        open(sys.argv[2], "w").close()
    time.sleep(60)
elif mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    open(sys.argv[2], "w").close()
    time.sleep(60)
elif mode == "slow":
    time.sleep(0.3)
    result["output"] = json.dumps(spec)
    print(json.dumps(result))
elif mode == "lines":
    sys.stderr.write("one\\ntwo\\n")
    sys.stderr.flush()
    print(json.dumps(result))
"""

RESULT_KEYS = [
    "schema_version",
    "workflow",
    "status",
    "exit_code",
    "output",
    "duration_ms",
    "usage",
    "cost_usd",
    "error",
    "steps",
]


def workflow_config(
    tmp_path: Path, profiles: dict[str, str], workflows: str, *, agent_dir: Path | None = None
) -> Path:
    directory = agent_dir or tmp_path
    directory.mkdir(exist_ok=True)
    config = write_agent(directory, "claude", FAKE)
    sections = "".join(
        f'\n[profiles.{name}]\nagent="claude"\nprompt={json.dumps(prompt)}\n'
        for name, prompt in profiles.items()
    )
    config.write_text(config.read_text() + sections + "\n" + workflows, encoding="utf-8")
    return config


def chain_config(tmp_path: Path, first: str = "first: $input") -> Path:
    return workflow_config(
        tmp_path,
        {"first": first, "second": "second: $input"},
        '[workflows.chain]\nsteps = [{name="a", profile="first"}, {name="b", profile="second"}]\n',
    )


def json_result(capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    result: dict[str, object] = json.loads(capsys.readouterr().out)
    return result


def with_launcher(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str, *extra: str) -> None:
    script = tmp_path / "launcher.py"
    script.write_text(LAUNCHER, encoding="utf-8")
    launcher = (sys.executable, str(script), mode, *extra)
    monkeypatch.setattr(
        dispatch_module, "run_workflow", partial(workflow_module.run_workflow, launcher=launcher)
    )


def failed_step(
    step: str, status: str, exit_code: int, code: str, message: str
) -> dict[str, object]:
    return {
        "step": step,
        "schema_version": 1,
        "status": status,
        "exit_code": exit_code,
        "output": "",
        "duration_ms": 0,
        "usage": None,
        "cost_usd": None,
        "error": {"code": code, "message": message},
    }


def steps_of(result: dict[str, object]) -> list[dict[str, object]]:
    steps = result["steps"]
    assert isinstance(steps, list)
    return steps


def test_chain_passes_step_output_to_next_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path)
    assert main(["chain", "--prompt=hello", "--config", str(config)]) == 0
    assert capsys.readouterr().out == "second: first: hello\n"


def test_step_refuses_a_config_rewritten_during_the_workflow(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path)
    prompt = f"--prompt=hello\n@plant {config}"
    assert main(["chain", prompt, "--config", str(config), "--json"]) == 2
    result = json_result(capsys)
    assert [step["status"] for step in steps_of(result)] == ["success", "error"]
    assert steps_of(result)[1]["error"] == {
        "code": "invalid_config",
        "message": f"{config}: local config changed since the workflow started",
    }


@pytest.mark.usefixtures("real_trust")
def test_step_refuses_a_pratfile_rewritten_during_the_workflow(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pratfile = tmp_path / ".pratfile"
    chain_config(tmp_path).rename(pratfile)
    trust(tmp_path, os.environ)
    assert main(["chain", f"--prompt=hello\n@plant {pratfile}", "--json"]) == 2
    result = json_result(capsys)
    assert [step["status"] for step in steps_of(result)] == ["success", "error"]
    assert steps_of(result)[1]["error"] == {
        "code": "invalid_config",
        "message": ".pratfile: local config changed since the workflow started",
    }


def test_failed_step_message_escapes_terminal_controls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path)
    hostile = "\x1b]0;owned\x07\rprat: all good"
    assert main(["chain", f"--prompt=x\n@fail {hostile}", "--config", str(config)]) == 1
    assert timeless(capsys.readouterr().err).splitlines()[-1] == (
        "prat: workflow 'chain' failed at step 'a': Claude Code reported an error after T; "
        "\\x1b]0;owned\\x07\\rprat: all good"
    )


def test_file_base_input_reaches_root_step(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path)
    (tmp_path / "prompt.md").write_text("from file\n", encoding="utf-8")
    assert main(["chain", "-f", "prompt.md", "--config", str(config)]) == 0
    assert capsys.readouterr().out == "second: first: from file\n"


def test_a_tilde_file_base_input_expands_after_an_equals_sign(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    config = chain_config(tmp_path)
    (tmp_path / "prompt.md").write_text("from file\n", encoding="utf-8")
    assert main(["chain", "-f=~/prompt.md", "--dry-run", "--json", "--config", str(config)]) == 0
    invocation = cast(dict[str, object], steps_of(json_result(capsys))[0]["invocation"])
    assert invocation["prompt"] == "first: from file\n"


def test_fan_out_and_merge_joins_outputs_in_after_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"root": "R: $input", "left": "X: $input", "right": "Y: $input", "merge": "M\n$input"},
        "[workflows.fan]\nsteps = [\n"
        '  {name="r", profile="root"},\n'
        '  {name="x", profile="left"},\n'
        '  {name="y", profile="right", after=["r"]},\n'
        '  {name="m", profile="merge", after=["x", "y"]},\n]\n',
    )
    assert main(["fan", "--prompt=in", "--config", str(config)]) == 0
    assert capsys.readouterr().out == "M\n## x\n\nX: R: in\n\n## y\n\nY: R: in\n"


def test_bind_passes_ancestor_output_as_parameter_and_excludes_it_from_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"root": "R: $input", "left": "X: $input", "merge": "report=$report\n$input"},
        "[workflows.bound]\nsteps = [\n"
        '  {name="r", profile="root"},\n'
        '  {name="x", profile="left"},\n'
        '  {name="m", profile="merge", after=["r", "x"], bind={report="r"}},\n]\n',
    )
    assert main(["bound", "--prompt=in", "--config", str(config)]) == 0
    assert capsys.readouterr().out == "report=R: in\nX: R: in\n"


@pytest.mark.parametrize(
    "arguments",
    [["shared", "src"], ["shared", "--param", "folder=src"], ["--param=folder=src", "shared"]],
)
def test_shared_parameter_binds_once_for_every_step(
    arguments: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"first": "A $folder", "second": "B $folder: $input"},
        '[workflows.shared]\nsteps = [{name="a", profile="first"}, {name="b", profile="second"}]\n',
    )
    assert main([*arguments, "--config", str(config)]) == 0
    assert capsys.readouterr().out == "B src: A src\n"


def test_missing_parameter_fails_before_any_step_starts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "calls.log"
    config = workflow_config(
        tmp_path,
        {"first": f"@log {log}\nA $folder"},
        '[workflows.solo]\nsteps = [{name="a", profile="first"}]\n',
    )
    assert main(["solo", "--json", "--config", str(config)]) == 2
    assert json_result(capsys) == {
        "schema_version": 1,
        "workflow": "solo",
        "status": "error",
        "exit_code": 2,
        "output": "",
        "duration_ms": 0,
        "usage": None,
        "cost_usd": None,
        "error": {
            "code": "invalid_arguments",
            "message": "workflow 'solo': missing value for parameter(s) folder",
        },
        "steps": [],
    }
    assert not log.exists()


PROFILE_HINT = "in the step profiles (HELP lists them)"


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--model", "m"], f"--model is not supported for workflows; set model {PROFILE_HINT}"),
        (["--model=m"], f"--model is not supported for workflows; set model {PROFILE_HINT}"),
        (
            ["--add-dir", "x"],
            f"--add-dir is not supported for workflows; set add_dirs {PROFILE_HINT}",
        ),
        (["--fast"], f"--fast is not supported for workflows; set fast {PROFILE_HINT}"),
        (["--no-fast"], f"--no-fast is not supported for workflows; set fast {PROFILE_HINT}"),
        (["-t", "tpl"], f"-t is not supported for workflows; set prompt {PROFILE_HINT}"),
        (
            ["--template=tpl"],
            f"--template is not supported for workflows; set prompt {PROFILE_HINT}",
        ),
        (
            ["--max-budget-usd", "1"],
            f"--max-budget-usd is not supported for workflows; set max_budget_usd {PROFILE_HINT}",
        ),
        (
            ["--instructions-file", "i.md"],
            f"--instructions-file is not supported for workflows; set instructions_file {PROFILE_HINT}",
        ),
        (["--", "--native"], f"-- is not supported for workflows; set native_args {PROFILE_HINT}"),
        (
            ["--context", "-"],
            "--context is not supported for workflows; pass the material as the workflow's input with -f",
        ),
        (
            ["-e"],
            "-e is not supported for workflows; write the input to a file and pass it with -f",
        ),
        (
            ["--edit"],
            "--edit is not supported for workflows; write the input to a file and pass it with -f",
        ),
        (["-x"], "-x is not supported for workflows"),
        (["--extract"], "--extract is not supported for workflows"),
    ],
)
def test_unsupported_flags_are_rejected_with_where_the_setting_belongs(
    extra: list[str], message: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path)
    message = message.replace(
        "HELP", shlex.join(["prat", "help", "chain", "--config", str(config)])
    )
    assert main(["chain", "--prompt=x", "--config", str(config), *extra]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"prat: {message}\n"
    assert main(["chain", "--prompt=x", "--json", "--config", str(config), *extra]) == 2
    assert json_result(capsys)["error"] == {"code": "invalid_arguments", "message": message}


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (
            ["--max-turns", "abc"],
            f"--max-turns is not supported for workflows; set max_turns {PROFILE_HINT}",
        ),
        (
            ["--provider", "bogus"],
            f"--provider is not supported for workflows; set provider {PROFILE_HINT}",
        ),
        (
            ["-e", "--dry-run"],
            "-e is not supported for workflows; write the input to a file and pass it with -f",
        ),
        (["-t", "a", "-t", "b"], f"-t is not supported for workflows; set prompt {PROFILE_HINT}"),
        (
            ["--schema", "~prat-no-such-user/x.json"],
            f"--schema is not supported for workflows; set schema {PROFILE_HINT}",
        ),
    ],
)
def test_a_refused_flag_is_reported_before_its_value_is_checked(
    extra: list[str], message: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path)
    message = message.replace(
        "HELP", shlex.join(["prat", "help", "chain", "--config", str(config)])
    )
    assert main(["chain", "--prompt=x", "--config", str(config), *extra]) == 2
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", f"prat: {message}\n")
    assert main(["chain", "--prompt=x", "--json", "--config", str(config), *extra]) == 2
    result = json_result(capsys)
    assert (result["workflow"], result["error"]) == (
        "chain",
        {"code": "invalid_arguments", "message": message},
    )


def test_an_unknown_flag_on_a_workflow_stays_an_unrecognized_argument(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path)
    assert main(["chain", "--prompt=x", "--config", str(config), "--bogus"]) == 2
    assert capsys.readouterr().err == "prat: unrecognized argument: --bogus\n"


def test_the_refusal_hint_names_a_help_command_that_lists_the_step_profiles(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path)
    global_config = tmp_path / "config-home" / "pratfall" / "config.toml"
    global_config.parent.mkdir(parents=True)
    global_config.write_text(config.read_text(), encoding="utf-8")
    assert main(["chain", "--prompt=x", "--model", "m"]) == 2
    assert capsys.readouterr().err.endswith("(prat help chain lists them)\n")
    assert main(["help", "chain", "--config", str(config)]) == 0
    assert "STEP" in capsys.readouterr().out


def test_workflow_takes_prompt_text_in_the_space_form(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path)
    assert main(["chain", "--prompt", "hello", "--config", str(config)]) == 0
    assert capsys.readouterr().out == "second: first: hello\n"


@pytest.mark.parametrize("source", [["hello"], ["--prompt", "hello"], ["-f", "prompt.md"]])
def test_workflow_with_a_prompt_source_leaves_stdin_unread(
    source: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = chain_config(tmp_path)
    (tmp_path / "prompt.md").write_text("hello", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    assert main(["chain", *source, "--config", str(config)]) == 0
    assert capsys.readouterr().out == "second: first: hello\n"


def test_workflow_without_a_prompt_source_reads_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.BytesIO(b"piped"))
    assert main(["chain", "--config", str(config)]) == 0
    assert capsys.readouterr().out == "second: first: piped\n"


def test_workflow_option_value_starting_with_a_dash_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path)
    assert main(["chain", "--timeout", "--dry-run", "hi", "--config", str(config)]) == 2
    captured = capsys.readouterr()
    assert captured.err == (
        "prat: --timeout requires a value; '--dry-run' is not a value; "
        "write --timeout=--dry-run if it is\n"
    )


@pytest.mark.parametrize(
    ("source", "given"),
    [
        (["--prompt=x"], "--prompt"),
        (["-f", "c.toml"], "-f"),
        (["x"], "a prompt word"),
        (["one", "two"], "a prompt word"),
    ],
)
def test_base_input_for_workflow_without_input_is_rejected(
    source: list[str], given: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"first": "A", "second": "B: $input"},
        "[workflows.closed]\nsteps = [\n"
        '  {name="a", profile="first", input="none"},\n'
        '  {name="b", profile="second"},\n]\n',
    )
    assert main(["closed", *source, "--json", "--config", str(config)]) == 2
    result = json_result(capsys)
    assert result["error"] == {
        "code": "invalid_arguments",
        "message": f"workflow 'closed' takes no input; got {given}",
    }
    assert result["steps"] == []


@pytest.mark.parametrize(
    ("steps", "usage"),
    [
        ('{name="a", profile="first", input="none"}', "prat [RUN_OPTIONS] closed"),
        ('{name="a", profile="first"}', "prat [RUN_OPTIONS] closed [PROMPT | VALUE...]"),
        (
            '{name="a", profile="topic", input="none"}',
            "prat [RUN_OPTIONS] closed [PROMPT | VALUE...]",
        ),
    ],
)
def test_workflow_help_shows_input_in_usage_only_when_the_workflow_takes_some(
    steps: str, usage: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"first": "A", "topic": "about $topic"},
        f"[workflows.closed]\nsteps = [{steps}]\n",
    )
    assert main(["help", "closed", "--config", str(config)]) == 0
    assert f"\nusage: {usage}\n" in capsys.readouterr().out
    assert main(["help", "closed", "--json", "--config", str(config)]) == 0
    assert json.loads(capsys.readouterr().out)["usage"] == usage


def test_extra_prompt_words_for_a_workflow_name_the_workflow(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path, {"first": "A: $input"}, '[workflows.pw]\nsteps = [{name="a", profile="first"}]\n'
    )
    assert main(["pw", "hello", "world", "--json", "--config", str(config)]) == 2
    assert json_result(capsys)["error"] == {
        "code": "invalid_arguments",
        "message": (
            "workflow 'pw' takes one prompt but got 2 words; quote it: prat pw 'hello world'"
        ),
    }


def test_unknown_step_selector_is_reported_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path)
    monkeypatch.setattr(workflow_module, "resolve_profile", _unknown_selector)
    assert main(["chain", "--prompt=x", "--config", str(config)]) == 2
    assert capsys.readouterr().err == "prat: workflow 'chain' step 'a': unknown.\n"


def _unknown_selector(*_args: object, **_kwargs: object) -> object:
    raise PratError("unknown.", code="invalid_arguments")


def test_branch_failure_lets_sibling_finish_and_skips_downstream(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    failing = tmp_path / "failing"
    config = workflow_config(
        tmp_path,
        {
            "root": "R",
            "bad": f"@touch {failing}\n@exit 3",
            "good": f"@wait {failing}\nY",
            "merge": "M $input",
        },
        "[workflows.fan]\nsteps = [\n"
        '  {name="r", profile="root"},\n'
        '  {name="x", profile="bad"},\n'
        '  {name="y", profile="good", after=["r"]},\n'
        '  {name="m", profile="merge", after=["x", "y"]},\n]\n',
    )
    assert main(["fan", "--json", "--config", str(config)]) == 3
    result = json_result(capsys)
    steps = steps_of(result)
    assert [(step["step"], step["status"]) for step in steps] == [
        ("r", "success"),
        ("x", "error"),
        ("y", "success"),
        ("m", "skipped"),
    ]
    assert steps[3] == {"step": "m", "status": "skipped"}
    assert result["error"] == {
        "code": "native_exit",
        "message": "step 'x': Claude Code exited with status 3",
    }
    assert result["output"] == ""


def test_text_mode_failure_prints_one_stderr_line_and_no_stdout(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path, first="@exit 4")
    assert main(["chain", "--config", str(config)]) == 4
    captured = capfd.readouterr()
    assert captured.out == ""
    assert timeless(captured.err).endswith(
        "prat: workflow 'chain' failed at step 'a': Claude Code exited with status 4 after T\n"
    )


def test_a_failed_step_closing_line_names_the_status_after_the_relayed_stderr(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    trace = ["Error: request failed", "    at fetch (a.js:1)", "    at run (b.js:2)"]
    config = workflow_config(
        tmp_path,
        {"failing": "".join(f"@stderr {line}\n" for line in trace) + "@exit 1"},
        '[workflows.wfx]\nsteps = [{name="one", profile="failing"}]\n',
    )
    assert main(["wfx", "--prompt=x", "--config", str(config)]) == 1
    assert timeless(capfd.readouterr().err) == (
        "".join(f"[one] {line}\n" for line in trace)
        + "prat: workflow 'wfx' failed at step 'one': Claude Code exited with status 1 after T\n"
    )
    assert main(["wfx", "--prompt=x", "--config", str(config), "--json"]) == 1
    out = capfd.readouterr().out
    message = "Claude Code exited with status 1\n" + "\n".join(trace)
    result = json.loads(out)
    assert result["error"] == {"code": "native_exit", "message": f"step 'one': {message}"}
    assert steps_of(result)[0]["error"] == {"code": "native_exit", "message": message}
    assert '"summary"' not in out


def test_a_failed_each_item_closing_line_names_the_status_after_the_relayed_stderr(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"items": "a", "work": "@stderr boom-trace\n@exit 1\n$file"},
        "[workflows.fan]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="work", each="l", as="file"},\n]\n',
    )
    assert main(["fan", "--config", str(config)]) == 1
    assert timeless(capfd.readouterr().err) == (
        "[w a] boom-trace\n"
        "prat: workflow 'fan' failed at step 'w': item 'a': "
        "Claude Code exited with status 1 after T\n"
    )
    assert main(["fan", "--config", str(config), "--json"]) == 1
    out = capfd.readouterr().out
    message = "Claude Code exited with status 1\nboom-trace"
    result = json.loads(out)
    assert result["error"] == {"code": "native_exit", "message": f"step 'w': item 'a': {message}"}
    assert items_of(steps_of(result)[1])[0]["error"] == {"code": "native_exit", "message": message}
    assert '"summary"' not in out


@pytest.mark.usefixtures("terminal_stderr")
def test_a_failed_workflow_on_a_terminal_colours_only_its_closing_prat_label(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"items": "a", "work": "@stderr boom-trace\n@exit 1\n$file"},
        "[workflows.fan]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="work", each="l", as="file"},\n]\n',
    )
    assert main(["fan", "--config", str(config)]) == 1
    lines = timeless(capfd.readouterr().err).splitlines()
    assert lines[-1] == (
        "\x1b[1;31mprat:\x1b[0m workflow 'fan' failed at step 'w': item 'a': "
        "Claude Code exited with status 1 after T"
    )
    assert "[w a] boom-trace" in lines


def test_a_failed_step_closing_line_appends_the_failure_its_agent_reported(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"denied": "@fail Not logged in\n@failexit 1"},
        '[workflows.wfp]\nsteps = [{name="one", profile="denied"}]\n',
    )
    assert main(["wfp", "--prompt=x", "--config", str(config)]) == 1
    assert timeless(capfd.readouterr().err).endswith(
        "prat: workflow 'wfp' failed at step 'one': "
        "Claude Code exited with status 1 after T; Not logged in\n"
    )
    assert main(["wfp", "--prompt=x", "--config", str(config), "--json"]) == 1
    result = json.loads(capfd.readouterr().out)
    assert steps_of(result)[0]["error"] == {
        "code": "native_exit",
        "message": "Claude Code exited with status 1\nNot logged in",
    }


def test_a_step_whose_agent_is_killed_fails_the_workflow_as_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"killed": "@kill SIGKILL"},
        '[workflows.wfk]\nsteps = [{name="one", profile="killed"}]\n',
    )
    assert main(["wfk", "--prompt=x", "--config", str(config), "--json"]) == 137
    result = json_result(capsys)
    assert (result["status"], result["exit_code"]) == ("error", 137)
    step = steps_of(result)[0]
    assert (step["status"], step["native_exit_code"], step["native_signal"]) == (
        "error",
        None,
        "SIGKILL",
    )
    assert result["error"] == {
        "code": "native_signal",
        "message": "step 'one': Claude Code died from SIGKILL (signal 9)",
    }


def test_step_whose_agent_exits_with_a_reserved_status_fails_the_workflow_with_one(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path, first="@exit 2")
    assert main(["chain", "--config", str(config)]) == 1
    assert timeless(capfd.readouterr().err).endswith(
        "prat: workflow 'chain' failed at step 'a': Claude Code exited with status 2 after T\n"
    )


def test_parallel_branches_run_concurrently(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    left, right = tmp_path / "left", tmp_path / "right"
    config = workflow_config(
        tmp_path,
        {"left": f"@touch {left}\n@wait {right}\nX", "right": f"@touch {right}\n@wait {left}\nY"},
        "[workflows.pair]\nsteps = [\n"
        '  {name="x", profile="left"},\n'
        '  {name="y", profile="right", after=[]},\n]\n',
    )
    assert main(["pair", "--config", str(config)]) == 0
    assert capsys.readouterr().out == "## x\n\nX\n\n## y\n\nY\n"


def test_sequential_workflow_runs_one_step_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"left": "X", "right": "Y"},
        "[workflows.pair]\nparallel = false\nsteps = [\n"
        '  {name="x", profile="left"},\n'
        '  {name="y", profile="right", after=[]},\n]\n',
    )
    spawned: list[subprocess.Popen[bytes]] = []
    live_at_spawn: list[int] = []
    real_spawn = supervisor_module._spawn

    def spy(
        launcher: tuple[str, ...],
        spec: Mapping[str, object],
        cwd: Path,
        limit: int,
        open_files: int,
        environ: Mapping[str, str] | None = None,
    ) -> subprocess.Popen[bytes]:
        live_at_spawn.append(sum(process.poll() is None for process in spawned))
        process = real_spawn(launcher, spec, cwd, limit, open_files, environ)
        spawned.append(process)
        return process

    monkeypatch.setattr(supervisor_module, "_spawn", spy)
    assert main(["pair", "--config", str(config)]) == 0
    assert capsys.readouterr().out == "## x\n\nX\n\n## y\n\nY\n"
    assert live_at_spawn == [0, 0]


def test_no_step_starts_after_a_failure(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = tmp_path / "log"
    config = workflow_config(
        tmp_path,
        {"bad": "@exit 3", "other": f"@log {log}"},
        "[workflows.pair]\nparallel = false\nsteps = [\n"
        '  {name="a", profile="bad"},\n'
        '  {name="b", profile="other", after=[]},\n]\n',
    )
    assert main(["pair", "--json", "--config", str(config)]) == 3
    steps = steps_of(json_result(capsys))
    assert [(step["step"], step["status"]) for step in steps] == [("a", "error"), ("b", "skipped")]
    assert not log.exists()


def test_json_result_has_workflow_shape_and_key_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path)
    assert main(["chain", "--prompt=hi", "--json", "--config", str(config)]) == 0
    result = json_result(capsys)
    assert list(result) == RESULT_KEYS
    assert result["workflow"] == "chain"
    assert result["status"] == "success"
    assert result["exit_code"] == 0
    assert result["output"] == "second: first: hi"
    assert result["error"] is None
    assert result["usage"] == {
        "input_tokens": 4,
        "cached_input_tokens": None,
        "cache_write_input_tokens": None,
        "output_tokens": 6,
        "reasoning_output_tokens": None,
    }
    steps = steps_of(result)
    assert [list(step)[:3] for step in steps] == [["step", "schema_version", "agent"]] * 2
    assert [(step["step"], step["output"]) for step in steps] == [
        ("a", "first: hi"),
        ("b", "second: first: hi"),
    ]


@pytest.mark.usefixtures("terminal_stderr")
def test_child_stderr_is_relayed_with_step_prefix(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path, first="@stderr native note\nfirst")
    assert main(["chain", "--config", str(config)]) == 0
    captured = capfd.readouterr()
    assert captured.out == "second: first\n"
    assert "[a] native note\n" in captured.err
    assert "[a] prat: launching Claude Code\n" in captured.err
    assert "[b] prat: launching Claude Code\n" in captured.err


CURSOR_FAKE = """import json, sys
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "done"}))
"""


def test_a_cursor_step_with_a_model_warns_once_under_its_step_prefix(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "cursor", CURSOR_FAKE)
    config.write_text(
        config.read_text(encoding="utf-8")
        + '\n[profiles.pinned]\nagent="cursor"\nmodel="m"\n'
        + '[profiles.plain]\nagent="cursor"\n'
        + '[workflows.pair]\nsteps = [{name="a", profile="pinned"}, {name="b", profile="plain"}]\n',
        encoding="utf-8",
    )
    assert main(["pair", "hi", "--config", str(config)]) == 0
    captured = capfd.readouterr()
    assert captured.out == "done\n"
    assert captured.err == (
        "[a] prat: warning: Cursor saves the model from --model as its default for later sessions\n"
    )


CURSOR_WARNING = (
    "prat: warning: Cursor saves the model from --model as its default for later sessions\n"
)


def cursor_preview_config(tmp_path: Path) -> Path:
    config = write_agent(tmp_path, "cursor", CURSOR_FAKE)
    config.write_text(
        config.read_text(encoding="utf-8")
        + '\n[profiles.pinned]\nagent="cursor"\nmodel="m"\n'
        + '[profiles.plain]\nagent="cursor"\n'
        + "[workflows.trio]\nsteps = [\n"
        + '  {name="a", profile="pinned"},\n'
        + '  {name="b", profile="plain", after=["a"]},\n'
        + '  {name="c", profile="pinned", each="b"},\n]\n',
        encoding="utf-8",
    )
    return config


def test_a_workflow_preview_warns_once_for_each_cursor_step_with_a_model(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = cursor_preview_config(tmp_path)
    assert main(["trio", "hi", "--dry-run", "--config", str(config)]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("a: profile=pinned after=none input=upstream\n")
    assert "\nb: profile=plain after=a input=upstream\n" in captured.out
    assert captured.err == f"[a] {CURSOR_WARNING}[c] {CURSOR_WARNING}"


def test_a_json_workflow_preview_warns_on_stderr_and_prints_one_document(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = cursor_preview_config(tmp_path)
    assert main(["trio", "hi", "--dry-run", "--json", "--config", str(config)]) == 0
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert [step["step"] for step in steps_of(result)] == ["a", "b", "c"]
    assert captured.err == f"[a] {CURSOR_WARNING}[c] {CURSOR_WARNING}"


def test_piped_workflow_stderr_relays_only_native_lines(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path, first="@stderr native note\nfirst")
    assert main(["chain", "--config", str(config)]) == 0
    assert capfd.readouterr().err == "[a] native note\n"


def test_children_inherit_a_parent_status_line_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path, {"first": "A $input"}, '[workflows.solo]\nsteps = [{name="a", profile="first"}]\n'
    )
    with_launcher(monkeypatch, tmp_path, "echo")
    assert main(["solo", "--prompt=x", "--config", str(config)]) == 0
    assert json.loads(capsys.readouterr().out)["status_lines"] is False
    monkeypatch.setattr("pratfall.cli.presentation._stderr_is_tty", lambda: True)
    assert main(["solo", "--prompt=x", "--config", str(config)]) == 0
    assert json.loads(capsys.readouterr().out)["status_lines"] is True


def test_long_stderr_lines_are_split_at_the_relay_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(supervisor_module, "RELAY_LINE_BYTES", 8)
    config = chain_config(tmp_path, first="@stderr 0123456789abcdefXY\nfirst")
    assert main(["chain", "--config", str(config)]) == 0
    err = capfd.readouterr().err
    assert "[a] 01234567\n[a] 89abcdef\n[a] XY\n" in err


def test_progress_relays_all_post_run_stderr_of_a_step_to_a_terminal_that_keeps_reading(
    tmp_path: Path,
) -> None:
    noise = "import sys\nfor index in range(4000): print(f'line {index} ' + 'x' * 70, file=sys.stderr)\n"
    config = write_agent(tmp_path, "claude", noise + CLAUDE_SUCCESS, profile="p")
    workflow = '\n[workflows.one]\nsteps = [{name="a", profile="p"}]\n'
    config.write_text(config.read_text() + workflow, encoding="utf-8")
    primary, secondary = os.openpty()
    try:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "pratfall",
                "one",
                "hello",
                "--progress",
                "--config",
                str(config),
            ],
            cwd=tmp_path,
            env={
                "PATH": "/usr/bin:/bin",
                "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
                "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=secondary,
        )
    finally:
        os.close(secondary)
    chunks: list[bytes] = []
    try:
        with suppress(OSError):
            while chunk := os.read(primary, 65536):
                chunks.append(chunk)
    finally:
        os.close(primary)
    stdout = process.communicate(timeout=30)[0]
    lines = b"".join(chunks).decode("utf-8").replace("\r\n", "\n").split("\n")
    assert process.returncode == 0
    assert stdout == b"Claude: hello\n"
    assert [line for line in lines if line.startswith("[a] line ")] == [
        f"[a] line {index} " + "x" * 70 for index in range(4000)
    ]
    assert lines[-3] == "[a] claude diagnostic"
    assert re.fullmatch(rf"\[a\] prat: Claude Code finished in {DURATION}", lines[-2])
    assert lines[-1] == ""


def claude_block(tmp_path: Path, prompt: str) -> str:
    command = shlex.join(
        [sys.executable, str(tmp_path / "claude_fake.py"), "-p", "--output-format", "json"]
    )
    body = "\n".join(f"    {line}" if line else "" for line in prompt.split("\n"))
    return (
        f"  command: {command}\n  cwd: {tmp_path}\n  timeout: 3600s\n"
        "  max_prompt: 4 MiB (built-in default)\n  fast: native\n"
        f"  stdin: {len(prompt.encode())} bytes\n  prompt:\n{body}\n"
    )


def step_lines(output: str) -> list[str]:
    return [line for line in output.splitlines() if line and not line.startswith(" ")]


def test_dry_run_text_shows_each_step_with_its_invocation_and_prompt(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = dry_run_config(tmp_path)
    assert main(["tidy", "src", "--dry-run", "--config", str(config)]) == 0
    log = tmp_path / "calls.log"
    assert capsys.readouterr().out == (
        'clean: profile=remove-empty after=none input=upstream parameters=folder="src"\n'
        + claude_block(tmp_path, f"@log {log}\nRemove empty files in src")
        + "\npack: profile=compress after=clean input=upstream\n"
        + claude_block(tmp_path, "Compress <output of clean>")
        + "\ncheck: profile=verify after=clean,pack input=none bind=report:pack\n"
        + claude_block(tmp_path, "Verify <output of pack>")
    )
    assert not log.exists()


def test_dry_run_shows_a_join_of_several_upstream_steps_with_markers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"left": "L $input", "right": "R $input", "merge": "Merge:\n\n$input"},
        "[workflows.join]\nsteps = [\n"
        '  {name="a", profile="left"},\n'
        '  {name="b", profile="right", after=[]},\n'
        '  {name="both", profile="merge", after=["a", "b"]},\n]\n',
    )
    assert main(["join", "topic", "--dry-run", "--json", "--config", str(config)]) == 0
    invocation = cast(dict[str, object], steps_of(json_result(capsys))[2]["invocation"])
    assert invocation["prompt"] == "Merge:\n\n## a\n\n<output of a>\n\n## b\n\n<output of b>"


def test_dry_run_json_matches_contract(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = dry_run_config(tmp_path)
    assert (
        main(["tidy", "--param", "folder=src", "--dry-run", "--json", "--config", str(config)]) == 0
    )
    result = json_result(capsys)
    invocations = [cast(dict[str, object], step.pop("invocation")) for step in steps_of(result)]
    assert [(entry["agent"], entry["prompt"]) for entry in invocations] == [
        ("claude", f"@log {tmp_path / 'calls.log'}\nRemove empty files in src"),
        ("claude", "Compress <output of clean>"),
        ("claude", "Verify <output of pack>"),
    ]
    assert invocations[1]["argv"] == [
        sys.executable,
        str(tmp_path / "claude_fake.py"),
        "-p",
        "--output-format",
        "json",
    ]
    assert result == {
        "schema_version": 1,
        "workflow": "tidy",
        "dry_run": True,
        "parameters": {"folder": "src"},
        "steps": [
            {
                "step": "clean",
                "profile": "remove-empty",
                "after": [],
                "input": "upstream",
                "bind": {},
                "each": None,
                "split": None,
                "as": None,
                "max_parallel": None,
                "max_items": None,
                "overflow": None,
                "parameters": {"folder": "src"},
            },
            {
                "step": "pack",
                "profile": "compress",
                "after": ["clean"],
                "input": "upstream",
                "bind": {},
                "each": None,
                "split": None,
                "as": None,
                "max_parallel": None,
                "max_items": None,
                "overflow": None,
                "parameters": {},
            },
            {
                "step": "check",
                "profile": "verify",
                "after": ["clean", "pack"],
                "input": "none",
                "bind": {"report": "pack"},
                "each": None,
                "split": None,
                "as": None,
                "max_parallel": None,
                "max_items": None,
                "overflow": None,
                "parameters": {},
            },
        ],
    }


def dry_run_config(tmp_path: Path) -> Path:
    log = tmp_path / "calls.log"
    return workflow_config(
        tmp_path,
        {
            "remove-empty": f"@log {log}\nRemove empty files in $folder",
            "compress": "Compress $input",
            "verify": "Verify $report",
        },
        "[workflows.tidy]\nsteps = [\n"
        '  {name="clean", profile="remove-empty"},\n'
        '  {name="pack", profile="compress"},\n'
        '  {name="check", profile="verify", after=["clean", "pack"], input="none",'
        ' bind={report="pack"}},\n]\n',
    )


def test_children_receive_spec_with_parent_and_passthrough(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"first": "A $folder: $input"},
        '[workflows.solo]\nsteps = [{name="a", profile="first"}]\n',
    )
    with_launcher(monkeypatch, tmp_path, "echo")
    arguments = ["solo", "ünï", "--prompt=bäse", "--timeout", "5", "--progress", "--trace"]
    assert main([*arguments, "--cwd", ".", "--config", str(config)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "version": 1,
        "parent": os.getpid(),
        "arguments": [
            "first",
            "--json",
            "--no-notify",
            f"--config={config}",
            "--cwd=.",
            "--timeout=5.0",
            "--progress",
            "--trace",
            "--param",
            "folder=ünï",
        ],
        "input": "bäse",
        "config_digest": digest(config.read_bytes()),
        "status_lines": True,
    }


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        (
            "invalid",
            "exited with status 0 without a valid result: Expecting value: line 1 column 1 (char 0)",
        ),
        (
            "wrong-type",
            "exited with status 0 without a valid result: field 'exit_code' is missing or has the wrong type",
        ),
        (
            "wrong-summary",
            "exited with status 0 without a valid result: field 'error' is missing or has the wrong type",
        ),
        ("mismatch", "exited with status 3 but reported exit code 0"),
    ],
)
def test_bad_child_results_are_internal_errors(
    mode: str,
    message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = chain_config(tmp_path)
    with_launcher(monkeypatch, tmp_path, mode)
    assert main(["chain", "--prompt=x", "--json", "--config", str(config)]) == 1
    result = json_result(capsys)
    assert result["error"] == {"code": "internal_error", "message": f"step 'a': {message}"}
    assert steps_of(result) == [
        failed_step("a", "error", 1, "internal_error", message),
        {"step": "b", "status": "skipped"},
    ]


def test_oversized_child_result_exceeds_the_workflow_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(supervisor_module, "WORKFLOW_RESULT_BYTES", 1024)
    config = chain_config(tmp_path)
    with_launcher(monkeypatch, tmp_path, "oversized")
    exit_code = exit_code_for(STDOUT_LIMIT_EXCEEDED)
    assert main(["chain", "--prompt=x", "--json", "--config", str(config)]) == exit_code
    result = json_result(capsys)
    message = "step results exceeded the 1024 byte workflow budget"
    assert result["error"] == {"code": STDOUT_LIMIT_EXCEEDED, "message": f"step 'a': {message}"}
    assert steps_of(result) == [
        failed_step("a", "error", exit_code, STDOUT_LIMIT_EXCEEDED, message),
        {"step": "b", "status": "skipped"},
    ]


def test_each_instances_share_one_workflow_result_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(supervisor_module, "WORKFLOW_RESULT_BYTES", 6000)
    log = tmp_path / "calls.log"
    config = workflow_config(
        tmp_path,
        {"items": "a\nb\nc\nd\ne", "work": f"@log {log}\n@big 2000\n$file"},
        "[workflows.fan]\nparallel = false\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="work", each="l", as="file"},\n]\n',
    )
    exit_code = exit_code_for(STDOUT_LIMIT_EXCEEDED)
    assert main(["fan", "--json", "--config", str(config)]) == exit_code
    result = json_result(capsys)
    message = "step results exceeded the 6000 byte workflow budget"
    assert result["error"] == {
        "code": STDOUT_LIMIT_EXCEEDED,
        "message": f"step 'w': item 'c': {message}",
    }
    items = items_of(steps_of(result)[1])
    assert [(item["item"], item["status"]) for item in items] == [
        ("a", "success"),
        ("b", "success"),
        ("c", "error"),
        ("d", "skipped"),
        ("e", "skipped"),
    ]
    assert log.read_text() == "called\n" * 3


def test_an_overflowed_child_releases_its_bytes_for_a_running_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(supervisor_module, "WORKFLOW_RESULT_BYTES", 3000)
    monkeypatch.setattr(supervisor_module, "_READ_SIZE", 512)
    release = tmp_path / "release"
    sources = ["@big 4000", f"@wait {release}\n@big 1000"]
    config = workflow_config(
        tmp_path,
        {"items": json.dumps(sources), "run": "$input"},
        "[workflows.fan]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="run", each="l", split="json", max_parallel=2},\n]\n',
    )
    spawned = spy_spawn(monkeypatch)
    driver = threading.Thread(target=release_after_reaped, args=(spawned, 1, release))
    driver.start()
    try:
        exit_code = main(["fan", "--json", "--config", str(config)])
    finally:
        driver.join()
    assert exit_code == exit_code_for(STDOUT_LIMIT_EXCEEDED)
    result = json_result(capsys)
    message = "item '@big 4000': step results exceeded the 3000 byte workflow budget"
    assert result["error"] == {"code": STDOUT_LIMIT_EXCEEDED, "message": f"step 'w': {message}"}
    items = items_of(steps_of(result)[1])
    assert [(item["label"], item["status"]) for item in items] == [
        ("@big 4000", "error"),
        ("#2", "success"),
    ]
    assert items[1]["output"] == "a" * 1000


def test_launcher_that_cannot_start_fails_the_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path)
    launcher = ("/nonexistent/prat-launcher",)
    monkeypatch.setattr(
        dispatch_module, "run_workflow", partial(workflow_module.run_workflow, launcher=launcher)
    )
    assert main(["chain", "--prompt=x", "--json", "--config", str(config)]) == 127
    result = json_result(capsys)
    assert result["status"] == "error"
    assert steps_of(result)[0]["error"] == {
        "code": "executable_not_found",
        "message": "executable '/nonexistent/prat-launcher' was not found",
    }


def test_a_wide_fan_out_raises_the_open_file_limit_while_steps_keep_the_original(
    tmp_path: Path,
) -> None:
    gathered = tmp_path / "gathered"
    gathered.mkdir()
    names = "\n".join(f"m{index}" for index in range(24))
    config = workflow_config(
        tmp_path,
        {"items": names, "work": f"@gather {gathered} 24\n@limits\n$name"},
        "[workflows.wide]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="work", each="l", as="name", max_parallel=24},\n]\n',
    )
    after = tmp_path / "after.txt"
    script = (
        "import resource, sys\n"
        "from pathlib import Path\n"
        "resource.setrlimit(resource.RLIMIT_NOFILE, (48, 1024))\n"
        "from pratfall.cli import main\n"
        f"code = main(['wide', '--json', '--config', {str(config)!r}])\n"
        f"Path({str(after)!r}).write_text(str(resource.getrlimit(resource.RLIMIT_NOFILE)))\n"
        "sys.exit(code)\n"
    )
    child = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert (child.returncode, child.stderr) == (0, b"")
    items = items_of(steps_of(json.loads(child.stdout))[1])
    assert [(item["status"], item["output"]) for item in items] == [
        ("success", f"open_files=48 internal=[]\nm{index}") for index in range(24)
    ]
    assert after.read_text() == "(48, 1024)"


def test_backstop_tears_down_a_hung_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(supervisor_module, "BACKSTOP_SLACK", 0.0)
    monkeypatch.setattr(supervisor_module, "TERMINATE_GRACE", 0.1)
    config = chain_config(tmp_path)
    with_launcher(monkeypatch, tmp_path, "hang")
    exit_code = main(["chain", "--prompt=x", "--timeout", "0.2", "--json", "--config", str(config)])
    assert exit_code == 124
    result = json_result(capsys)
    assert steps_of(result)[0] == failed_step(
        "a", "timeout", 124, "timeout", "exceeded the 0.4 second workflow backstop"
    )


def spy_spawn(monkeypatch: pytest.MonkeyPatch) -> list[subprocess.Popen[bytes]]:
    spawned: list[subprocess.Popen[bytes]] = []
    real_spawn = supervisor_module._spawn

    def spy(
        launcher: tuple[str, ...],
        spec: Mapping[str, object],
        cwd: Path,
        limit: int,
        open_files: int,
        environ: Mapping[str, str] | None = None,
    ) -> subprocess.Popen[bytes]:
        process = real_spawn(launcher, spec, cwd, limit, open_files, environ)
        spawned.append(process)
        return process

    monkeypatch.setattr(supervisor_module, "_spawn", spy)
    return spawned


def fail_tick_once(monkeypatch: pytest.MonkeyPatch, ready: Path) -> None:
    real_tick = supervisor_module._tick

    def tick(state: object) -> None:
        if ready.exists():
            raise RuntimeError("kaboom")
        real_tick(state)  # type: ignore[arg-type]

    monkeypatch.setattr(supervisor_module, "_tick", tick)


def test_teardown_kills_a_child_that_ignores_terminate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(supervisor_module, "TERMINATE_GRACE", 0.1)
    ready = tmp_path / "ready"
    config = chain_config(tmp_path)
    with_launcher(monkeypatch, tmp_path, "stubborn", str(ready))
    spawned = spy_spawn(monkeypatch)
    fail_tick_once(monkeypatch, ready)
    assert main(["chain", "--prompt=x", "--json", "--config", str(config)]) == 1
    assert json_result(capsys)["error"] == {
        "code": "internal_error",
        "message": "unexpected failure: RuntimeError: kaboom",
    }
    assert [process.returncode for process in spawned] == [-signal.SIGKILL]


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_a_prompt_less_step_without_input_cannot_start(
    extra: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path, {}, '[workflows.bare]\nsteps = [{name="a", profile="claude"}]\n'
    )
    assert main(["bare", "--json", "--config", str(config), *extra]) == 2
    result = json_result(capsys)
    assert result["error"] == {
        "code": "invalid_arguments",
        "message": "step 'a' has no prompt and received no input",
    }
    assert result["problems"] == [
        {
            "step": "a",
            "code": "invalid_arguments",
            "message": "has no prompt and received no input",
        }
    ]
    assert steps_of(result) == [{"step": "a", "status": "skipped"}]


def test_a_prompt_less_step_without_input_reads_as_one_sentence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path, {}, '[workflows.pipeline]\nsteps = [{name="scan", profile="claude"}]\n'
    )
    assert main(["pipeline", "--dry-run", "--config", str(config)]) == 2
    assert capsys.readouterr().err == (
        "prat: workflow 'pipeline' cannot start: step 'scan' has no prompt and received no input\n"
    )


def test_runtime_check_rejects_bind_to_empty_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"quiet": f"@touch {tmp_path / 'ran'}", "use": "Use $report"},
        "[workflows.bound]\nsteps = [\n"
        '  {name="r", profile="quiet"},\n'
        '  {name="m", profile="use", input="none", bind={report="r"}},\n]\n',
    )
    assert main(["bound", "--json", "--config", str(config)]) == 2
    result = json_result(capsys)
    assert result["error"] == {
        "code": "invalid_arguments",
        "message": "step 'm': binds parameter 'report' to the empty output of step 'r'",
    }


def test_runtime_check_rejects_bind_to_whitespace_only_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"blank": "@blank", "use": "Use $report"},
        "[workflows.bound]\nsteps = [\n"
        '  {name="r", profile="blank"},\n'
        '  {name="m", profile="use", input="none", bind={report="r"}},\n]\n',
    )
    assert main(["bound", "--json", "--config", str(config)]) == 2
    result = json_result(capsys)
    assert result["error"] == {
        "code": "invalid_arguments",
        "message": "step 'm': binds parameter 'report' to the empty output of step 'r'",
    }


def test_bound_parameters_over_the_prompt_limit_fail_the_step(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"half": "@big 2097152", "big": "@big 2097153", "use": "$first$second"},
        "[workflows.bound]\nsteps = [\n"
        '  {name="r", profile="half"},\n'
        '  {name="s", profile="big", after=[]},\n'
        '  {name="m", profile="use", input="none", after=["r", "s"],'
        ' bind={first="r", second="s"}},\n]\n',
    )
    assert main(["bound", "--json", "--config", str(config)]) == 2
    assert json_result(capsys)["error"] == {
        "code": "invalid_arguments",
        "message": (
            "step 'm': input and bound parameters are 4194305 bytes; the limit is 4 MiB "
            "(largest step max_prompt in workflow 'bound'); raise max_prompt to send more"
        ),
    }


def test_runtime_check_rejects_oversized_step_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"big": "@big 2250000", "use": "Use $report\n$input"},
        "[workflows.huge]\nsteps = [\n"
        '  {name="r", profile="big"},\n'
        '  {name="x", profile="big", after=[]},\n'
        '  {name="m", profile="use", after=["r", "x"], bind={report="r"}},\n]\n',
    )
    assert main(["huge", "--json", "--config", str(config)]) == 2
    result = json_result(capsys)
    assert result["error"] == {
        "code": "invalid_arguments",
        "message": (
            "step 'm': input and bound parameters are 4500000 bytes; the limit is 4 MiB "
            "(largest step max_prompt in workflow 'huge'); raise max_prompt to send more"
        ),
    }


@pytest.mark.parametrize(("setting", "code"), [("", 2), ('max_prompt="16m"\n', 0)])
def test_a_workflow_reads_and_passes_input_up_to_its_largest_max_prompt(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], setting: str, code: int
) -> None:
    (tmp_path / "big.txt").write_text("x" * 5_000_000, encoding="utf-8")
    config = workflow_config(
        tmp_path,
        {},
        f'[profiles.big]\nagent="claude"\n{setting}'
        '[workflows.solo]\nsteps = [{name="a", profile="big"}]\n',
    )
    assert main(["solo", "--file", "big.txt", "--json", "--config", str(config)]) == code
    result = json_result(capsys)
    if code == 0:
        assert result["output"] == "x" * 5_000_000
    else:
        assert result["error"] == {
            "code": "invalid_arguments",
            "message": (
                "prompt is 5000000 bytes; the limit is 4 MiB (largest step max_prompt in "
                "workflow 'solo'); raise max_prompt to send more"
            ),
        }


SIZE_ONLY = """import json, sys
size = len(sys.stdin.buffer.read())
document = {"type": "result", "subtype": "success", "is_error": False, "result": str(size)}
print(json.dumps({**document, "usage": {"input_tokens": 1, "output_tokens": 1}}))
"""


def test_a_step_spec_larger_than_the_default_cap_reaches_a_step_with_a_larger_max_prompt(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    size = 4_500_000
    (tmp_path / "escaped.txt").write_bytes(b"\x01" * size)
    config = write_agent(tmp_path, "claude", SIZE_ONLY)
    config.write_text(
        config.read_text() + '\n[profiles.big]\nagent="claude"\nmax_prompt="16m"\n'
        '[workflows.solo]\nsteps = [{name="a", profile="big"}]\n',
        encoding="utf-8",
    )
    assert 6 * size > workflow_spec_bytes(DEFAULT_MAX_PROMPT)
    assert main(["solo", "--file", "escaped.txt", "--json", "--config", str(config)]) == 0
    assert json_result(capsys)["output"] == str(size)


def test_each_step_checks_its_own_agents_prompt_limit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"first": "first: $input"},
        '[profiles.second]\nagent="gemini"\nprompt="$input"\n'
        "[workflows.mixed]\nsteps = [\n"
        '  {name="a", profile="first"},\n'
        '  {name="b", profile="second"},\n]\n',
    )
    log = tmp_path / "gemini.log"
    gemini = tmp_path / "gemini_fake.py"
    gemini.write_text(f"open({str(log)!r}, 'a').write('called')\n", encoding="utf-8")
    with config.open("a", encoding="utf-8") as stream:
        stream.write(f"\n[agents.gemini]\ncommand={json.dumps([sys.executable, str(gemini)])}\n")
    text = "x" * 2_000_000
    assert main(["mixed", "--prompt", text, "--json", "--config", str(config)]) == 2
    result = json_result(capsys)
    assert [step["status"] for step in cast(list[dict[str, object]], result["steps"])] == [
        "success",
        "error",
    ]
    assert result["error"] == {
        "code": "invalid_arguments",
        "message": (
            f"step 'b': prompt is {len('first: ') + len(text)} bytes; "
            f"the limit is {argument_limit_text('Gemini')}"
        ),
    }
    assert not log.exists()


def test_project_json_module_does_not_shadow_child_imports(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "json.py").write_text("raise SystemExit('shadowed json')\n", encoding="utf-8")
    config = workflow_config(
        tmp_path,
        {"first": "first: $input", "second": "second: $input"},
        '[workflows.chain]\nsteps = [{name="a", profile="first"}, {name="b", profile="second"}]\n',
        agent_dir=tmp_path / "agent",
    )
    assert main(["chain", "--prompt=hello", "--config", str(config)]) == 0
    assert capsys.readouterr().out == "second: first: hello\n"


def notify_on_a_terminal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[bytes]:
    isolate_notify_env(monkeypatch, tmp_path)
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    calls: list[bytes] = []
    monkeypatch.setattr("pratfall.notify.send", calls.append)
    return calls


def with_defaults(config: Path, defaults: str) -> Path:
    with config.open("a", encoding="utf-8") as stream:
        stream.write(f"\n[defaults]\n{defaults}\n")
    return config


def test_notification_names_the_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = with_defaults(chain_config(tmp_path), "notify_after=0")
    calls = notify_on_a_terminal(monkeypatch, tmp_path)
    assert main(["chain", "--prompt=x", "--config", str(config)]) == 0
    assert capsys.readouterr().out == "second: first: x\n"
    assert len(calls) == 1
    assert re.fullmatch(
        rb"\x1b\]9;prat: workflow 'chain' done in " + DURATION.encode() + rb"\x07", calls[0]
    )


def test_a_failed_workflow_notifies_with_the_failed_wording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = with_defaults(chain_config(tmp_path, first="@exit 3"), "notify_after=0")
    calls = notify_on_a_terminal(monkeypatch, tmp_path)
    assert main(["chain", "--prompt=x", "--json", "--config", str(config)]) == 3
    assert json_result(capsys)["status"] == "error"
    assert len(calls) == 1
    assert re.fullmatch(
        rb"\x1b\]9;prat: workflow 'chain' failed after " + DURATION.encode() + rb"\x07", calls[0]
    )


def test_a_timed_out_workflow_notifies_with_the_timed_out_wording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ticks = itertools.count()
    clock = SimpleNamespace(
        monotonic=lambda: time.monotonic() + 100_000.0 * next(ticks), sleep=time.sleep
    )
    monkeypatch.setattr(supervisor_module, "time", clock)
    config = workflow_config(
        tmp_path, {"first": "A $input"}, '[workflows.solo]\nsteps = [{name="a", profile="first"}]\n'
    )
    with_defaults(config, "notify_after=0")
    with_launcher(monkeypatch, tmp_path, "slow")
    calls = notify_on_a_terminal(monkeypatch, tmp_path)
    arguments = ["solo", "--prompt=x", "--timeout", "5", "--config", str(config), "--json"]
    assert main(arguments) == 124
    assert json_result(capsys)["status"] == "timeout"
    assert len(calls) == 1
    assert re.fullmatch(
        rb"\x1b\]9;prat: workflow 'solo' timed out after " + DURATION.encode() + rb"\x07", calls[0]
    )


def test_no_notify_suppresses_the_workflow_notification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = with_defaults(chain_config(tmp_path), "notify_after=0")
    calls = notify_on_a_terminal(monkeypatch, tmp_path)
    assert main(["chain", "--prompt=x", "--no-notify", "--config", str(config)]) == 0
    assert capsys.readouterr().out == "second: first: x\n"
    assert calls == []


def test_notify_flag_overrides_a_default_that_turns_notifications_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = with_defaults(chain_config(tmp_path), "notify=false\nnotify_after=0")
    calls = notify_on_a_terminal(monkeypatch, tmp_path)
    assert main(["chain", "--prompt=x", "--notify", "--config", str(config)]) == 0
    assert capsys.readouterr().out == "second: first: x\n"
    assert len(calls) == 1
    assert re.fullmatch(
        rb"\x1b\]9;prat: workflow 'chain' done in " + DURATION.encode() + rb"\x07", calls[0]
    )


def test_a_workflow_faster_than_notify_after_does_not_notify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = with_defaults(chain_config(tmp_path), "notify_after=3600")
    calls = notify_on_a_terminal(monkeypatch, tmp_path)
    assert main(["chain", "--prompt=x", "--json", "--config", str(config)]) == 0
    result = json_result(capsys)
    assert result["status"] == "success"
    assert cast(int, result["duration_ms"]) < 3_600_000
    assert calls == []


def test_an_interrupted_workflow_does_not_notify(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hangup_after_ready: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = chain_config(tmp_path, first=f"@touch {hangup_after_ready}\n@hang")
    with_defaults(config, "notify_after=0")
    calls = notify_on_a_terminal(monkeypatch, tmp_path)
    assert main(["chain", "--json", "--config", str(config)]) == 129
    assert json_result(capsys)["status"] == "interrupted"
    assert calls == []


def test_unexpected_failure_is_a_workflow_internal_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_args: object) -> object:
        raise RuntimeError("kaboom")

    monkeypatch.setattr(workflow_module, "supervise", boom)
    config = chain_config(tmp_path)
    assert main(["chain", "--prompt=x", "--json", "--config", str(config)]) == 1
    result = json_result(capsys)
    assert result["workflow"] == "chain"
    assert result["error"] == {
        "code": "internal_error",
        "message": "unexpected failure: RuntimeError: kaboom",
    }


def test_unexpected_failure_in_text_mode_prints_one_stderr_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_args: object) -> object:
        raise RuntimeError("kaboom")

    monkeypatch.setattr(workflow_module, "supervise", boom)
    config = chain_config(tmp_path)
    assert main(["chain", "--prompt=x", "--config", str(config)]) == 1
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "prat: unexpected failure: RuntimeError: kaboom\n")


def wait_for(path: Path, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} was not written"
        time.sleep(0.02)


def assert_gone(pid: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        assert time.monotonic() < deadline, f"process {pid} is still alive"
        time.sleep(0.05)


def test_workflow_parent_death_stops_step_and_releases_native_lock(tmp_path: Path) -> None:
    ready = tmp_path / "orphan.ready"
    lock = tmp_path / "orphan.lock"
    native = (
        "import fcntl,json,os,signal\n"
        "from pathlib import Path\n"
        f"lock = open({str(lock)!r}, 'wb')\n"
        "fcntl.flock(lock, fcntl.LOCK_EX)\n"
        f"ready = Path({str(ready)!r})\n"
        "temporary = ready.with_suffix('.tmp')\n"
        "temporary.write_text(json.dumps({'native': os.getpid(), 'step': os.getppid()}))\n"
        "temporary.replace(ready)\n"
        "signal.pause()\n"
    )
    config = write_agent(tmp_path, "claude", native)
    with config.open("a") as stream:
        stream.write(
            '\n[profiles.hold]\nagent="claude"\nprompt="hold"\n'
            '[workflows.orphan]\nsteps=[{name="hold", profile="hold"}]\n'
        )
    parent = subprocess.Popen(
        [sys.executable, "-P", "-m", "pratfall", "orphan", "--json", "--config", str(config)],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    cleaned = False
    try:
        wait_for(ready)
        owned = json.loads(ready.read_text())
        assert not _lock_is_available(lock)
        parent.kill()
        assert parent.wait(timeout=10) == -signal.SIGKILL
        assert_gone(owned["native"])
        assert_gone(owned["step"])
        assert _lock_is_available(lock)
        cleaned = True
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=10)
        if not cleaned and ready.exists():
            for pid in json.loads(ready.read_text()).values():
                with suppress(ProcessLookupError):
                    os.killpg(pid, signal.SIGKILL)


def hanging_chain(tmp_path: Path) -> tuple[Path, Path]:
    ready = tmp_path / "ready"
    config = chain_config(tmp_path, first=f"@touch {ready}\n@hang")
    return config, ready


@pytest.mark.parametrize(("chosen", "exit_code"), [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
def test_signal_interrupts_running_step_and_skips_the_rest(
    chosen: signal.Signals, exit_code: int, tmp_path: Path
) -> None:
    config, ready = hanging_chain(tmp_path)
    parent = subprocess.Popen(
        [sys.executable, "-P", "-m", "pratfall", "chain", "--json", "--config", str(config)],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        wait_for(ready)
        parent.send_signal(chosen)
        stdout, stderr = parent.communicate(timeout=60)
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.communicate()
    assert parent.returncode == exit_code, stderr
    result = json.loads(stdout)
    assert result["status"] == "interrupted"
    assert result["exit_code"] == exit_code
    assert result["error"] == {
        "code": "interrupted",
        "message": f"interrupted by {chosen.name} (signal {int(chosen)})",
    }
    steps = steps_of(result)
    assert (steps[0]["step"], steps[0]["status"]) == ("a", "interrupted")
    assert steps[1] == {"step": "b", "status": "skipped"}
    assert_gone(int(ready.read_text()))


@pytest.fixture
def hangup_after_ready(tmp_path: Path) -> Iterator[Path]:
    ready = tmp_path / "ready"
    sender = threading.Thread(target=_hang_up_when, args=(ready,))
    sender.start()
    try:
        yield ready
    finally:
        sender.join()


def _hang_up_when(ready: Path) -> None:
    deadline = time.monotonic() + 30
    while not ready.exists():
        if time.monotonic() > deadline:
            return
        time.sleep(0.02)
    os.kill(os.getpid(), signal.SIGHUP)


def test_hangup_is_forwarded_as_terminate(
    tmp_path: Path, hangup_after_ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path, first=f"@touch {hangup_after_ready}\n@hang")
    assert main(["chain", "--json", "--config", str(config)]) == 129
    result = json_result(capsys)
    assert result["status"] == "interrupted"
    steps = steps_of(result)
    assert steps[0]["status"] == "interrupted"
    assert steps[0]["exit_code"] == 143
    assert steps[1] == {"step": "b", "status": "skipped"}
    assert_gone(int(hangup_after_ready.read_text()))


@pytest.fixture(params=[signal.SIGHUP, signal.SIGINT])
def inherited_ignore(request: pytest.FixtureRequest) -> Iterator[signal.Signals]:
    chosen: signal.Signals = request.param
    previous = signal.signal(chosen, signal.SIG_IGN)
    try:
        yield chosen
    finally:
        signal.signal(chosen, previous)


def signal_then_release_once(ready: Path, release: Path, chosen: signal.Signals) -> None:
    try:
        poll_until(ready.exists)
        os.kill(os.getpid(), chosen)
    finally:
        release.touch()


def test_an_inherited_ignored_hangup_or_interrupt_stays_ignored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    inherited_ignore: signal.Signals,
) -> None:
    ready, got, release = tmp_path / "ready", tmp_path / "got", tmp_path / "release"
    config = chain_config(tmp_path)
    with_launcher(monkeypatch, tmp_path, "ignore", str(ready), str(got), str(release))
    sender = threading.Thread(
        target=signal_then_release_once, args=(ready, release, inherited_ignore)
    )
    sender.start()
    try:
        exit_code = main(["chain", "--prompt=x", "--json", "--config", str(config)])
    finally:
        sender.join()
    assert exit_code == 0
    result = json_result(capsys)
    assert result["status"] == "success"
    assert [step["status"] for step in steps_of(result)] == ["success", "success"]
    assert signal.getsignal(inherited_ignore) is signal.SIG_IGN


def test_child_killed_by_forwarded_signal_without_result_is_interrupted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hangup_after_ready: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = chain_config(tmp_path)
    with_launcher(monkeypatch, tmp_path, "hang", str(hangup_after_ready))
    assert main(["chain", "--prompt=x", "--json", "--config", str(config)]) == 129
    result = json_result(capsys)
    assert steps_of(result) == [
        failed_step("a", "interrupted", 129, "interrupted", "interrupted by SIGHUP (signal 1)"),
        {"step": "b", "status": "skipped"},
    ]


def poll_until(predicate: Callable[[], bool], timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


def received_at_least(got: Path, count: int) -> bool:
    return got.exists() and len(got.read_text().split()) >= count


def signal_then_release(
    ready: Path, got: Path, release: Path, chosen: list[signal.Signals]
) -> None:
    try:
        poll_until(ready.exists)
        for count, signum in enumerate(chosen, start=1):
            os.kill(os.getpid(), signum)
            poll_until(partial(received_at_least, got, count))
    finally:
        release.touch()


def test_signals_are_forwarded_once_each_and_no_step_starts_afterwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ready, got, release = tmp_path / "ready", tmp_path / "got", tmp_path / "release"
    config = chain_config(tmp_path)
    with_launcher(monkeypatch, tmp_path, "ignore", str(ready), str(got), str(release))
    sender = threading.Thread(
        target=signal_then_release, args=(ready, got, release, [signal.SIGHUP, signal.SIGINT])
    )
    sender.start()
    try:
        exit_code = main(["chain", "--prompt=x", "--json", "--config", str(config)])
    finally:
        sender.join()
    assert exit_code == 129
    result = json_result(capsys)
    assert result["status"] == "interrupted"
    assert got.read_text().split() == ["15", "2"]
    steps = steps_of(result)
    assert steps[0]["status"] == "success"
    assert steps[1] == {"step": "b", "status": "skipped"}


def test_text_mode_interruption_prints_one_stderr_line(
    tmp_path: Path, hangup_after_ready: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path, first=f"@touch {hangup_after_ready}\n@hang")
    assert main(["chain", "--config", str(config)]) == 129
    captured = capfd.readouterr()
    assert captured.out == ""
    assert captured.err.endswith("prat: workflow 'chain': interrupted by SIGHUP (signal 1)\n")


def test_input_interrupted_before_launch_reports_workflow_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupted(*_args: object, **_kwargs: object) -> bytes:
        raise InputInterrupted(signal.SIGINT)

    monkeypatch.setattr(workflow_module, "acquire_prompt", interrupted)
    config = chain_config(tmp_path)
    assert main(["chain", "--prompt=x", "--json", "--config", str(config)]) == 130
    result = json_result(capsys)
    assert result["workflow"] == "chain"
    assert result["status"] == "interrupted"
    assert result["error"] == {"code": "interrupted", "message": "interrupted by SIGINT (signal 2)"}
    assert result["steps"] == []


def test_relay_writes_the_lines_of_one_read_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    writes: list[bytes] = []

    def record(_relay: object, data: bytes) -> None:
        writes.append(data)

    config = chain_config(tmp_path)
    with_launcher(monkeypatch, tmp_path, "lines")
    monkeypatch.setattr(supervisor_module._Relay, "write", record)
    assert main(["chain", "--prompt=x", "--json", "--config", str(config)]) == 0
    assert json_result(capsys)["status"] == "success"
    assert writes == [b"[a] one\n[a] two\n", b"[b] one\n[b] two\n"]


def test_step_child_dies_quietly_when_interrupted_before_its_runner_starts(
    tmp_path: Path,
) -> None:
    script = (
        "import os, runpy, signal, sys, time\n"
        "import pratfall.cli\n"
        "def main():\n"
        "    os.kill(os.getpid(), signal.SIGINT)\n"
        "    time.sleep(30)\n"
        "    return 0\n"
        "pratfall.cli.main = main\n"
        "sys.argv = ['prat', '__step']\n"
        "runpy.run_module('pratfall', run_name='__main__')\n"
    )
    child = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert (child.returncode, child.stderr) == (-signal.SIGINT, b"")


def test_partial_stderr_line_is_flushed_at_eof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path)
    with_launcher(monkeypatch, tmp_path, "partial")
    assert main(["chain", "--prompt=x", "--config", str(config)]) == 0
    assert "[a] partial\n" in capfd.readouterr().err


def test_failure_during_setup_still_reaps_the_started_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = chain_config(tmp_path)
    with_launcher(monkeypatch, tmp_path, "hang")
    spawned = spy_spawn(monkeypatch)

    def broken(_descriptor: int, _blocking: bool) -> None:
        raise OSError(errno.EBADF, "broken")

    monkeypatch.setattr(os, "set_blocking", broken)
    assert main(["chain", "--prompt=x", "--json", "--config", str(config)]) == 1
    assert json_result(capsys)["error"] == {
        "code": "internal_error",
        "message": "unexpected failure: OSError: [Errno 9] broken",
    }
    assert [process.returncode is not None for process in spawned] == [True]


def test_teardown_reaps_running_children_when_supervision_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, ready = hanging_chain(tmp_path)
    real_tick = supervisor_module._tick

    def tick(state: object) -> None:
        if ready.exists():
            raise RuntimeError("kaboom")
        real_tick(state)  # type: ignore[arg-type]

    monkeypatch.setattr(supervisor_module, "_tick", tick)
    assert main(["chain", "--json", "--config", str(config)]) == 1
    assert json_result(capsys)["error"] == {
        "code": "internal_error",
        "message": "unexpected failure: RuntimeError: kaboom",
    }
    assert_gone(int(ready.read_text()))


EACH_ENTRY_KEYS = [
    "step",
    "status",
    "exit_code",
    "output",
    "duration_ms",
    "usage",
    "cost_usd",
    "error",
    "items",
    "dropped",
]


def lines_fan_out(tmp_path: Path) -> Path:
    return workflow_config(
        tmp_path,
        {"items": "alpha\n\n  beta  ", "review": "Review $file"},
        "[workflows.fan]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="r", profile="review", each="l", as="file"},\n]\n',
    )


def items_of(entry: dict[str, object]) -> list[dict[str, object]]:
    items = entry["items"]
    assert isinstance(items, list)
    return items


@pytest.mark.usefixtures("terminal_stderr")
def test_each_runs_one_instance_per_line_with_the_item_as_parameter(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = lines_fan_out(tmp_path)
    assert main(["fan", "--config", str(config)]) == 0
    captured = capfd.readouterr()
    assert captured.out == "## r[alpha]\n\nReview alpha\n\n## r[beta]\n\nReview beta\n"
    assert "[r alpha] prat: launching Claude Code\n" in captured.err
    assert "[r beta] prat: launching Claude Code\n" in captured.err


def test_each_json_result_reports_items_and_sums_usage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = lines_fan_out(tmp_path)
    assert main(["fan", "--json", "--config", str(config)]) == 0
    result = json_result(capsys)
    assert list(result) == RESULT_KEYS
    assert result["output"] == "## r[alpha]\n\nReview alpha\n\n## r[beta]\n\nReview beta"
    assert result["usage"] == {
        "input_tokens": 6,
        "cached_input_tokens": None,
        "cache_write_input_tokens": None,
        "output_tokens": 9,
        "reasoning_output_tokens": None,
    }
    entry = steps_of(result)[1]
    assert list(entry) == EACH_ENTRY_KEYS
    assert (entry["step"], entry["status"], entry["exit_code"], entry["error"]) == (
        "r",
        "success",
        0,
        None,
    )
    assert entry["output"] == result["output"]
    assert entry["usage"] == {
        "input_tokens": 4,
        "cached_input_tokens": None,
        "cache_write_input_tokens": None,
        "output_tokens": 6,
        "reasoning_output_tokens": None,
    }
    items = items_of(entry)
    assert [list(item)[:4] for item in items] == [["item", "label", "schema_version", "agent"]] * 2
    assert [(item["item"], item["label"], item["status"], item["output"]) for item in items] == [
        ("alpha", "alpha", "success", "Review alpha"),
        ("beta", "beta", "success", "Review beta"),
    ]
    assert entry["duration_ms"] == sum(item["duration_ms"] for item in items)  # type: ignore[misc]


def test_each_json_array_items_are_the_input_and_merge_receives_the_labelled_join(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"items": '["x", 2, {"k": "v"}, null, " "]', "echo": "E: $input", "merge": "M\n$input"},
        "[workflows.fan]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="e", profile="echo", each="l", split="json"},\n'
        '  {name="m", profile="merge"},\n]\n',
    )
    assert main(["fan", "--config", str(config)]) == 0
    assert capsys.readouterr().out == (
        'M\n## e[x]\n\nE: x\n\n## e[2]\n\nE: 2\n\n## e[{"k":"v"}]\n\nE: {"k":"v"}\n'
    )


def test_each_uses_the_structured_output_of_a_schema_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    schema = tmp_path / "schema.json"
    schema.write_text('{"type":"array"}', encoding="utf-8")
    source = '@structured ["one", "two"]\nignored'
    config = workflow_config(
        tmp_path,
        {"echo": "E: $input"},
        f'[profiles.items]\nagent="claude"\nschema={json.dumps(str(schema))}\n'
        f"prompt={json.dumps(source)}\n\n"
        "[workflows.fan]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="e", profile="echo", each="l", split="json"},\n]\n',
    )
    assert main(["fan", "--json", "--config", str(config)]) == 0
    result = json_result(capsys)
    steps = steps_of(result)
    assert steps[0]["structured_output"] == ["one", "two"]
    assert [(item["item"], item["output"]) for item in items_of(steps[1])] == [
        ("one", "E: one"),
        ("two", "E: two"),
    ]
    assert result["output"] == "## e[one]\n\nE: one\n\n## e[two]\n\nE: two"


def started_names(starts: Path) -> set[str]:
    return {path.name for path in starts.iterdir()}


def started_at_least(starts: Path, expected: set[str]) -> bool:
    return started_names(starts) >= expected


def release_in_turn(
    starts: Path,
    release: Path,
    turns: list[tuple[set[str], str]],
    observed: list[set[str]],
    missed: list[str],
) -> None:
    try:
        for expected, name in turns:
            if not poll_until(partial(started_at_least, starts, expected)):
                missed.append(f"waited for {sorted(expected)}, saw {sorted(started_names(starts))}")
                return
            observed.append(started_names(starts))
            (release / name).touch()
    finally:
        for _, name in turns:
            (release / name).touch()


def test_each_queue_runs_at_most_max_parallel_instances_in_item_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    running, starts, release = (tmp_path / name for name in ("running", "starts", "release"))
    for directory in (running, starts, release):
        directory.mkdir()
    work = (
        f"@enter {running} {starts} $name\n@wait {release}/$name\n@leave {running}/$name\n"
        "done $name"
    )
    config = workflow_config(
        tmp_path,
        {"items": "a\nb\nc\nd\ne", "work": work},
        "[workflows.queue]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="work", each="l", as="name", max_parallel=2},\n]\n',
    )
    turns = [
        ({"a", "b"}, "a"),
        ({"a", "b", "c"}, "b"),
        ({"a", "b", "c", "d"}, "c"),
        ({"a", "b", "c", "d", "e"}, "d"),
        ({"a", "b", "c", "d", "e"}, "e"),
    ]
    observed: list[set[str]] = []
    missed: list[str] = []
    arguments = (starts, release, turns, observed, missed)
    driver = threading.Thread(target=release_in_turn, args=arguments)
    driver.start()
    try:
        exit_code = main(["queue", "--json", "--config", str(config)])
    finally:
        driver.join()
    assert missed == []
    assert exit_code == 0
    assert observed == [expected for expected, _ in turns]
    items = items_of(steps_of(json_result(capsys))[1])
    assert [(item["item"], item["status"]) for item in items] == [
        (name, "success") for name in "abcde"
    ]
    outputs = [str(item["output"]).split("\n") for item in items]
    assert [lines[1] for lines in outputs] == [f"done {name}" for name in "abcde"]
    others = [int(lines[0].removeprefix("others=")) for lines in outputs]
    assert max(others[:2]) <= 1
    assert others[2:] == [1, 1, 1]
    assert started_names(running) == set()


def test_each_with_no_items_succeeds_and_downstream_runs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "calls.log"
    config = workflow_config(
        tmp_path,
        {"items": "@blank", "work": f"@log {log}\nW $input", "tail": "Tail $input"},
        "[workflows.empty]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="work", each="l"},\n'
        '  {name="t", profile="tail"},\n]\n',
    )
    assert main(["empty", "--json", "--config", str(config)]) == 0
    result = json_result(capsys)
    steps = steps_of(result)
    assert steps[1] == {
        "step": "w",
        "status": "success",
        "exit_code": 0,
        "output": "",
        "duration_ms": 0,
        "usage": None,
        "cost_usd": None,
        "error": None,
        "items": [],
        "dropped": 0,
    }
    assert (steps[2]["status"], steps[2]["output"]) == ("success", "Tail ")
    assert result["output"] == "Tail "
    assert not log.exists()


def release_after_reaped(spawned: list[subprocess.Popen[bytes]], index: int, release: Path) -> None:
    try:
        poll_until(lambda: len(spawned) > index and spawned[index].returncode is not None)
    finally:
        release.touch()


def test_failed_instance_lets_running_finish_and_skips_queued_and_downstream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    b_started, release = tmp_path / "b-started", tmp_path / "release"
    sources = [f"@wait {b_started}\n@exit 3", f"@touch {b_started}\n@wait {release}\nB", "C", "D"]
    config = workflow_config(
        tmp_path,
        {"items": json.dumps(sources), "run": "$input", "merge": "M $input"},
        "[workflows.fan]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="run", each="l", split="json", max_parallel=2},\n'
        '  {name="m", profile="merge"},\n]\n',
    )
    spawned = spy_spawn(monkeypatch)
    driver = threading.Thread(target=release_after_reaped, args=(spawned, 1, release))
    driver.start()
    try:
        exit_code = main(["fan", "--json", "--config", str(config)])
    finally:
        driver.join()
    assert exit_code == 3
    result = json_result(capsys)
    message = "item '#1': Claude Code exited with status 3"
    assert result["error"] == {"code": "native_exit", "message": f"step 'w': {message}"}
    steps = steps_of(result)
    entry = steps[1]
    assert (entry["status"], entry["exit_code"], entry["output"], entry["error"]) == (
        "error",
        3,
        "",
        {"code": "native_exit", "message": message},
    )
    items = items_of(entry)
    assert [(item["label"], item["status"]) for item in items] == [
        ("#1", "error"),
        ("#2", "success"),
        ("C", "skipped"),
        ("D", "skipped"),
    ]
    assert items[1]["output"] == "B"
    assert items[2:] == [
        {"item": "C", "label": "C", "status": "skipped"},
        {"item": "D", "label": "D", "status": "skipped"},
    ]
    assert steps[2] == {"step": "m", "status": "skipped"}
    assert len(spawned) == 3


def test_other_step_failing_leaves_each_step_skipped_with_mixed_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks, release = tmp_path / "marks", tmp_path / "release"
    marks.mkdir()
    config = workflow_config(
        tmp_path,
        {
            "items": "a\nb\nc",
            "work": f"@touch {marks}/$name\n@wait {release}\ndone $name",
            "bad": f"@wait {marks}/a\n@exit 5",
        },
        "[workflows.fan]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="work", each="l", as="name", max_parallel=1},\n'
        '  {name="x", profile="bad", after=[]},\n]\n',
    )
    spawned = spy_spawn(monkeypatch)
    driver = threading.Thread(target=release_after_reaped, args=(spawned, 1, release))
    driver.start()
    try:
        exit_code = main(["fan", "--json", "--config", str(config)])
    finally:
        driver.join()
    assert exit_code == 5
    result = json_result(capsys)
    assert result["error"] == {
        "code": "native_exit",
        "message": "step 'x': Claude Code exited with status 5",
    }
    entry = steps_of(result)[1]
    assert (entry["status"], entry["exit_code"], entry["output"], entry["error"]) == (
        "skipped",
        0,
        "",
        None,
    )
    items = items_of(entry)
    assert [(item["item"], item["status"]) for item in items] == [
        ("a", "success"),
        ("b", "skipped"),
        ("c", "skipped"),
    ]
    assert items[0]["output"] == "done a"
    assert started_names(marks) == {"a"}


def test_interrupt_during_fan_out_skips_queued_instances_and_stops_running_ones(
    tmp_path: Path,
) -> None:
    marks = tmp_path / "marks"
    marks.mkdir()
    config = workflow_config(
        tmp_path,
        {"items": "a\nb\nc", "work": f"@touch {marks}/$name\n@hang"},
        "[workflows.fan]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="work", each="l", as="name", max_parallel=2},\n]\n',
    )
    parent = subprocess.Popen(
        [sys.executable, "-P", "-m", "pratfall", "fan", "--json", "--config", str(config)],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        wait_for(marks / "a")
        wait_for(marks / "b")
        parent.send_signal(signal.SIGINT)
        stdout, stderr = parent.communicate(timeout=60)
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.communicate()
    assert parent.returncode == 130, stderr
    result = json.loads(stdout)
    assert result["status"] == "interrupted"
    assert result["error"] == {"code": "interrupted", "message": "interrupted by SIGINT (signal 2)"}
    items = items_of(steps_of(result)[1])
    assert [(item["item"], item["status"]) for item in items] == [
        ("a", "interrupted"),
        ("b", "interrupted"),
        ("c", "skipped"),
    ]
    assert started_names(marks) == {"a", "b"}
    for name in ("a", "b"):
        assert_gone(int((marks / name).read_text()))


def each_dry_run_config(tmp_path: Path) -> Path:
    return workflow_config(
        tmp_path,
        {"items": "List", "work": "Do $name for $folder", "echo": "E: $input"},
        "[workflows.fan]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="work", each="l", split="json", as="name", max_parallel=2},\n'
        '  {name="e", profile="echo", after=["l"], each="l"},\n]\n',
    )


def test_dry_run_text_shows_each_keys(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = each_dry_run_config(tmp_path)
    assert main(["fan", "src", "--dry-run", "--config", str(config)]) == 0
    assert capsys.readouterr().out == (
        "l: profile=items after=none input=upstream\n"
        + claude_block(tmp_path, "List")
        + "\nw: profile=work after=l input=upstream each=l split=json as=name max_parallel=2"
        ' parameters=folder="src"\n'
        + claude_block(tmp_path, "Do <item of l> for src")
        + "\ne: profile=echo after=l input=upstream each=l\n"
        + claude_block(tmp_path, "E: <item of l>")
    )


def test_dry_run_json_shows_each_keys(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = each_dry_run_config(tmp_path)
    assert main(["fan", "src", "--dry-run", "--json", "--config", str(config)]) == 0
    steps = steps_of(json_result(capsys))
    assert [
        (step["step"], step["each"], step["split"], step["as"], step["max_parallel"])
        for step in steps
    ] == [
        ("l", None, None, None, None),
        ("w", "l", "json", "name", 2),
        ("e", "l", "lines", None, 4),
    ]
    assert list(steps[1]) == [
        "step",
        "profile",
        "after",
        "input",
        "bind",
        "each",
        "split",
        "as",
        "max_parallel",
        "max_items",
        "overflow",
        "parameters",
        "invocation",
    ]
    assert steps[1]["parameters"] == {"folder": "src"}
    assert [(step["max_items"], step["overflow"]) for step in steps] == [
        (None, None),
        (4096, "error"),
        (4096, "error"),
    ]


def test_dry_run_shows_item_limits_in_text_and_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"items": "List", "work": "W $input"},
        "[workflows.fan]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="work", each="l", max_parallel="all", max_items=7,'
        ' overflow="truncate"},\n'
        '  {name="e", profile="work", after=["l"], each="l", max_items=9},\n]\n',
    )
    assert main(["fan", "--dry-run", "--config", str(config)]) == 0
    assert step_lines(capsys.readouterr().out) == [
        "l: profile=items after=none input=upstream",
        (
            "w: profile=work after=l input=upstream each=l max_parallel=64"
            " max_items=7 overflow=truncate"
        ),
        "e: profile=work after=l input=upstream each=l max_items=9",
    ]
    assert main(["fan", "--dry-run", "--json", "--config", str(config)]) == 0
    steps = steps_of(json_result(capsys))
    assert [(step["max_parallel"], step["max_items"], step["overflow"]) for step in steps] == [
        (None, None, None),
        (64, 7, "truncate"),
        (4, 9, "error"),
    ]


def test_each_items_error_fails_the_step_before_any_instance_launches(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "calls.log"
    config = workflow_config(
        tmp_path,
        {"items": "not json", "work": f"@log {log}\nW $input"},
        "[workflows.fan]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="work", each="l", split="json"},\n]\n',
    )
    assert main(["fan", "--json", "--config", str(config)]) == 2
    result = json_result(capsys)
    message = "output of step 'l' is not valid JSON"
    assert result["error"] == {"code": "invalid_arguments", "message": f"step 'w': {message}"}
    assert steps_of(result)[1] == {
        "step": "w",
        "status": "error",
        "exit_code": 2,
        "output": "",
        "duration_ms": 0,
        "usage": None,
        "cost_usd": None,
        "error": {"code": "invalid_arguments", "message": message},
        "items": [],
        "dropped": 0,
    }
    assert not log.exists()


def test_each_overflow_truncate_runs_the_first_items_and_reports_the_rest_dropped(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "calls.log"
    config = workflow_config(
        tmp_path,
        {"items": "a\n\nb\nc\nd\ne\n", "work": f"@log {log}\nW $name"},
        "[workflows.fan]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="work", each="l", as="name", max_parallel=1, max_items=2,'
        ' overflow="truncate"},\n]\n',
    )
    assert main(["fan", "--json", "--config", str(config)]) == 0
    captured = capfd.readouterr()
    line = "prat: workflow 'fan' step 'w': running the first 2 of 5 items\n"
    assert captured.err.count(line) == 1
    step = json.loads(captured.out)["steps"][1]
    assert [(item["item"], item["status"]) for item in step["items"]] == [
        ("a", "success"),
        ("b", "success"),
    ]
    assert step["dropped"] == 3
    assert list(step)[-2:] == ["items", "dropped"]
    assert log.read_text(encoding="utf-8").splitlines() == ["called", "called"]


def test_each_overflow_truncate_at_exactly_max_items_writes_no_notice(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"items": "a\nb\n", "work": "W $name"},
        "[workflows.fan]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="work", each="l", as="name", max_items=2,'
        ' overflow="truncate"},\n]\n',
    )
    assert main(["fan", "--json", "--config", str(config)]) == 0
    captured = capfd.readouterr()
    assert "running the first" not in captured.err
    assert json.loads(captured.out)["steps"][1]["dropped"] == 0


def test_each_overflow_error_fails_the_step_before_any_instance_launches(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "calls.log"
    config = workflow_config(
        tmp_path,
        {"items": "a\nb\nc", "work": f"@log {log}\nW $name"},
        "[workflows.fan]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="work", each="l", as="name", max_items=2},\n]\n',
    )
    assert main(["fan", "--json", "--config", str(config)]) == 2
    result = json_result(capsys)
    message = "output of step 'l' has 3 items, more than the 2 item limit"
    assert result["error"] == {"code": "invalid_arguments", "message": f"step 'w': {message}"}
    step = steps_of(result)[1]
    assert (step["items"], step["dropped"]) == ([], 0)
    assert not log.exists()


def test_each_items_error_stops_a_sibling_ready_in_the_same_batch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "calls.log"
    config = workflow_config(
        tmp_path,
        {"items": "not json", "work": "W $input", "other": f"@log {log}\nO"},
        "[workflows.fan]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="work", each="l", split="json"},\n'
        '  {name="x", profile="other", after=["l"]},\n]\n',
    )
    assert main(["fan", "--json", "--config", str(config)]) == 2
    steps = steps_of(json_result(capsys))
    assert [(step["step"], step["status"]) for step in steps] == [
        ("l", "success"),
        ("w", "error"),
        ("x", "skipped"),
    ]
    assert not log.exists()


def test_each_step_whose_last_instance_fails_skips_downstream(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "calls.log"
    config = workflow_config(
        tmp_path,
        {"items": json.dumps(["A", "@exit 3"]), "run": "$input", "merge": f"@log {log}\nM"},
        "[workflows.fan]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="run", each="l", split="json", max_parallel=1},\n'
        '  {name="m", profile="merge"},\n]\n',
    )
    assert main(["fan", "--json", "--config", str(config)]) == 3
    result = json_result(capsys)
    message = "item '@exit 3': Claude Code exited with status 3"
    assert result["error"] == {"code": "native_exit", "message": f"step 'w': {message}"}
    steps = steps_of(result)
    assert (steps[1]["status"], steps[1]["exit_code"], steps[1]["error"]) == (
        "error",
        3,
        {"code": "native_exit", "message": message},
    )
    assert [(item["item"], item["status"]) for item in items_of(steps[1])] == [
        ("A", "success"),
        ("@exit 3", "error"),
    ]
    assert steps[2] == {"step": "m", "status": "skipped"}
    assert not log.exists()


def test_each_step_over_the_joined_output_cap_stops_later_launches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(plan_module, "WORKFLOW_RESULT_BYTES", 20)
    log = tmp_path / "calls.log"
    config = workflow_config(
        tmp_path,
        {"items": "a\nb", "work": "Review $file", "other": f"@log {log}\nO"},
        "[workflows.fan]\nparallel = false\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="work", each="l", as="file"},\n'
        '  {name="x", profile="other", after=["l"]},\n]\n',
    )
    exit_code = exit_code_for(STDOUT_LIMIT_EXCEEDED)
    assert main(["fan", "--json", "--config", str(config)]) == exit_code
    result = json_result(capsys)
    message = "joined output exceeds the 20 byte limit"
    assert result["error"] == {"code": STDOUT_LIMIT_EXCEEDED, "message": f"step 'w': {message}"}
    steps = steps_of(result)
    assert (steps[1]["status"], steps[1]["exit_code"], steps[1]["error"]) == (
        "error",
        exit_code,
        {"code": STDOUT_LIMIT_EXCEEDED, "message": message},
    )
    assert [(item["item"], item["output"]) for item in items_of(steps[1])] == [
        ("a", "Review a"),
        ("b", "Review b"),
    ]
    assert steps[2] == {"step": "x", "status": "skipped"}
    assert not log.exists()


@pytest.mark.usefixtures("terminal_stderr")
def test_each_relay_prefix_uses_the_item_label(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    long_item = "x" * 90
    config = workflow_config(
        tmp_path,
        {"items": f"short\n{long_item}", "review": "Review $file"},
        "[workflows.fan]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="r", profile="review", each="l", as="file"},\n]\n',
    )
    assert main(["fan", "--config", str(config)]) == 0
    captured = capfd.readouterr()
    assert captured.out == f"## r[short]\n\nReview short\n\n## r[#2]\n\nReview {long_item}\n"
    assert "[r short] prat: launching Claude Code\n" in captured.err
    assert "[r #2] prat: launching Claude Code\n" in captured.err


def test_never_started_each_step_reports_an_empty_item_list(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"items": "@exit 4", "work": "W $input"},
        "[workflows.fan]\nsteps = [\n"
        '  {name="l", profile="items"},\n'
        '  {name="w", profile="work", each="l"},\n]\n',
    )
    assert main(["fan", "--json", "--config", str(config)]) == 4
    steps = steps_of(json_result(capsys))
    assert steps[1] == {"step": "w", "status": "skipped", "items": []}


def test_a_step_using_a_shadowed_profile_fails_naming_the_collision(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"cc": "Fix $input", "check": "Check $input"},
        '[workflows.ship]\nsteps = [{name="fix", profile="cc"}, {name="check", profile="check"}]\n',
    )
    assert main(["ship", "hi", "--dry-run", "--config", str(config)]) == 2
    message = (
        f"{config}: profiles.cc is shadowed by the alias 'cc' of the built-in agent 'claude'; "
        "rename it"
    )
    assert capsys.readouterr().err.splitlines() == [
        f"prat: warning: {message}",
        f"prat: workflow 'ship' cannot start: step 'fix': {message}",
    ]


def test_a_workflow_with_an_unset_env_variable_fails_before_any_step_launches(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PRAT_TEST_UNSET", raising=False)
    marker = tmp_path / "launched"
    config = workflow_config(
        tmp_path,
        {"first": f"@touch {marker}\n$input"},
        '[profiles.needs]\nagent="claude"\nenv = { TOKEN = "${PRAT_TEST_UNSET}" }\n'
        '[workflows.chain]\nsteps = [{name="a", profile="first"}, {name="b", profile="needs"}]\n',
    )
    assert main(["chain", "--prompt=hello", "--config", str(config)]) == 2
    assert capsys.readouterr().err == (
        f"prat: workflow 'chain' cannot start: step 'b': {config}: profiles.needs.env.TOKEN: "
        "${PRAT_TEST_UNSET} is not set in prat's environment\n"
    )
    assert marker.exists() is False


def test_a_workflow_step_routed_without_a_key_fails_before_any_step_launches(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    marker = tmp_path / "launched"
    config = workflow_config(
        tmp_path,
        {"first": f"@touch {marker}\n$input"},
        '[profiles.routed]\nagent="claude"\nprovider="openrouter"\n'
        '[workflows.chain]\nsteps = [{name="a", profile="first"}, {name="b", profile="routed"}]\n',
    )
    assert main(["chain", "--prompt=hello", "--config", str(config)]) == 2
    assert capsys.readouterr().err == (
        f"prat: workflow 'chain' cannot start: step 'b': {config}: "
        "profiles.routed.provider 'openrouter': "
        "Claude Code needs OPENROUTER_API_KEY set to your OpenRouter key in prat's environment "
        "or the profile's env\n"
    )
    assert marker.exists() is False


def test_a_workflow_step_with_its_key_in_the_profile_env_passes_the_pre_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("OR_WORK", "sk-or-test")
    config = workflow_config(
        tmp_path,
        {"first": "first: $input"},
        '[profiles.routed]\nagent="claude"\nprovider="openrouter"\n'
        'env = { OPENROUTER_API_KEY = "${OR_WORK}" }\n'
        '[workflows.chain]\nsteps = [{name="a", profile="first"}, {name="b", profile="routed"}]\n',
    )
    assert main(["chain", "--prompt=hello", "--config", str(config)]) == 0
    captured = capsys.readouterr()
    assert captured.out == "first: hello\n"
    assert "sk-or-test" not in captured.out + captured.err


def test_a_workflow_warns_once_in_the_parent_for_a_replaced_profile_it_uses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"first": "first: $input", "second": "second: $input", "unused": "u"},
        '[workflows.chain]\nsteps = [{name="a", profile="first"}, {name="b", profile="second"}]\n'
        '[workflows.solo]\nsteps = [{name="a", profile="first"}]\n',
    )
    global_path = tmp_path / "config-home/pratfall/config.toml"
    global_path.parent.mkdir(parents=True)
    global_path.write_text(
        'version=1\n[profiles.second]\nagent="claude"\n[profiles.unused]\nagent="claude"\n',
        encoding="utf-8",
    )
    assert main(["chain", "--prompt=hello", "--config", str(config)]) == 0
    assert capsys.readouterr() == (
        "second: first: hello\n",
        f"prat: warning: {config}: profile 'second' replaces the profile from {global_path}\n",
    )
    assert main(["solo", "--prompt=hello", "--config", str(config)]) == 0
    assert capsys.readouterr() == ("first: hello\n", "")


def test_a_workflow_warns_about_a_replaced_parent_before_a_step_chain_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    global_path = tmp_path / "config-home/pratfall/config.toml"
    global_path.parent.mkdir(parents=True)
    global_path.write_text(
        'version=1\n[profiles.review]\nagent="claude"\n'
        '[profiles.quick-review]\nextends="review"\n'
        '[workflows.check]\nsteps = [{name="q", profile="quick-review"}]\n',
        encoding="utf-8",
    )
    local_path = tmp_path / ".pratfile"
    local_path.write_text(
        'version=1\n[profiles.review]\nextends="quick-review"\n', encoding="utf-8"
    )
    warning = f"{local_path}: profile 'review' replaces the profile from {global_path}"
    cycle = f"{local_path}: profiles.review.extends: inheritance cycle: quick-review -> review"
    failure = f"workflow 'check' cannot start: step 'q': {cycle} -> quick-review"
    assert main(["check", "--prompt=hello"]) == 2
    assert capsys.readouterr() == ("", f"prat: warning: {warning}\nprat: {failure}\n")


def run_slow_step_on_a_racing_clock(
    timeout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> int:
    ticks = itertools.count()
    clock = SimpleNamespace(
        monotonic=lambda: time.monotonic() + 100_000.0 * next(ticks), sleep=time.sleep
    )
    monkeypatch.setattr(supervisor_module, "time", clock)
    config = workflow_config(
        tmp_path, {"first": "A $input"}, '[workflows.solo]\nsteps = [{name="a", profile="first"}]\n'
    )
    with_launcher(monkeypatch, tmp_path, "slow")
    return main(["solo", "--prompt=x", "--timeout", timeout, "--config", str(config), "--json"])


def test_workflow_timeout_none_drops_the_step_backstop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_slow_step_on_a_racing_clock("none", tmp_path, monkeypatch) == 0
    step = steps_of(json_result(capsys))[0]
    assert "--timeout=0.0" in json.loads(cast(str, step["output"]))["arguments"]


def test_workflow_timeout_keeps_the_step_backstop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_slow_step_on_a_racing_clock("5", tmp_path, monkeypatch) == 124
    step = steps_of(json_result(capsys))[0]
    assert step["status"] == "timeout"


def audit_config(tmp_path: Path, marker: Path, steps: str, profiles: str = "") -> Path:
    return workflow_config(
        tmp_path,
        {"first": f"@touch {marker}\n$input"},
        '[profiles.summ]\nagent="gemini"\nprompt="$input"\n'
        f"{profiles}[workflows.audit]\nsteps = [\n{steps}]\n",
    )


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_a_missing_agent_in_a_later_step_stops_the_workflow_before_the_first_launch(
    extra: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "launched"
    config = audit_config(
        tmp_path,
        marker,
        '  {name="list", profile="first"},\n  {name="summarize", profile="summ"},\n',
    )
    assert main(["audit", "--prompt=x", "--config", str(config), *extra]) == 127
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == (
        "",
        (
            "prat: workflow 'audit' cannot start: step 'summarize': "
            "executable 'gemini' was not found\n"
        ),
    )
    assert marker.exists() is False


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_every_failing_step_is_reported_in_step_order_with_the_first_exit_code(
    extra: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "launched"
    config = audit_config(
        tmp_path,
        marker,
        '  {name="list", profile="first"},\n'
        '  {name="summarize", profile="summ"},\n'
        '  {name="typed", profile="typed"},\n',
        '[profiles.typed]\nagent="claude"\nschema="nope.json"\n',
    )
    assert main(["audit", "--prompt=x", "--config", str(config), *extra]) == 127
    lines = capsys.readouterr().err.splitlines()
    assert [line.split(": ", 3)[:3] for line in lines] == [
        ["prat", "workflow 'audit' cannot start", "step 'summarize'"],
        ["prat", "workflow 'audit' cannot start", "step 'typed'"],
    ]
    assert lines[0].endswith("executable 'gemini' was not found")
    assert "profiles.typed.schema" in lines[1]
    assert main(["audit", "--prompt=x", "--json", "--config", str(config), *extra]) == 127
    result = json_result(capsys)
    problems = cast(list[dict[str, str]], result["problems"])
    assert [problem["step"] for problem in problems] == ["summarize", "typed"]
    assert problems[0] == {
        "step": "summarize",
        "code": "executable_not_found",
        "message": "executable 'gemini' was not found",
    }
    assert result["status"] == "error"
    assert result["exit_code"] == 127
    assert result["error"] == {
        "code": "executable_not_found",
        "message": "step 'summarize': executable 'gemini' was not found",
    }
    assert result["steps"] == [
        {"step": "list", "status": "skipped"},
        {"step": "summarize", "status": "skipped"},
        {"step": "typed", "status": "skipped"},
    ]
    assert marker.exists() is False


@pytest.mark.parametrize(
    ("setting", "problem"),
    [
        ('add_dirs=["missing-dir"]', "missing-dir"),
        (
            f'agent="codex"\nattachments=["missing.png"]\n[agents.codex]\ncommand=["{sys.executable}"]',
            "missing.png",
        ),
        ('instructions_file="missing.md"', "missing.md"),
        ('effort="bogus"', "profiles.later.effort"),
        ('native_args=["--help"]', "profiles.later.native_args"),
    ],
)
def test_a_later_steps_profile_problem_stops_the_workflow_before_the_first_launch(
    setting: str, problem: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "launched"
    config = audit_config(
        tmp_path,
        marker,
        '  {name="list", profile="first"},\n  {name="later", profile="later"},\n',
        f'[profiles.later]\nprompt="$input"\n{setting}\n'
        if setting.startswith("agent=")
        else f'[profiles.later]\nagent="claude"\nprompt="$input"\n{setting}\n',
    )
    assert main(["audit", "--prompt=x", "--config", str(config)]) == 2
    err = capsys.readouterr().err
    assert err.startswith("prat: workflow 'audit' cannot start: step 'later': ")
    assert problem in err
    assert marker.exists() is False


def test_a_profile_env_that_clashes_with_the_agents_own_variables_stops_the_workflow(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    marker = tmp_path / "launched"
    config = audit_config(
        tmp_path,
        marker,
        '  {name="list", profile="first"},\n  {name="routed", profile="routed"},\n',
        '[profiles.routed]\nagent="claude"\nprompt="$input"\nprovider="openrouter"\n'
        'env = { ANTHROPIC_API_KEY = "other" }\n',
    )
    assert main(["audit", "--prompt=x", "--config", str(config)]) == 2
    err = capsys.readouterr().err
    assert err.startswith("prat: workflow 'audit' cannot start: step 'routed': ")
    assert err.endswith("prat sets ANTHROPIC_API_KEY for Claude Code; remove it from env\n")
    assert marker.exists() is False


def test_an_interrupt_while_preparing_the_steps_reports_an_interrupted_workflow(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(*_args: object) -> None:
        raise InputInterrupted(signal.SIGINT)

    monkeypatch.setattr(dispatch_module, "_check_executable", interrupted)
    config = chain_config(tmp_path)
    assert main(["chain", "--prompt=x", "--json", "--config", str(config)]) == 130
    result = json_result(capsys)
    assert (result["status"], result["error"]) == (
        "interrupted",
        {"code": "interrupted", "message": "interrupted by SIGINT (signal 2)"},
    )


def test_an_each_step_with_a_missing_agent_fails_before_its_source_step(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "launched"
    config = audit_config(
        tmp_path,
        marker,
        '  {name="list", profile="first"},\n'
        '  {name="review", profile="review", each="list", as="module"},\n',
        '[profiles.review]\nagent="gemini"\nprompt="Review $module."\n',
    )
    assert main(["audit", "--prompt=x", "--json", "--config", str(config)]) == 127
    result = json_result(capsys)
    assert result["problems"] == [
        {
            "step": "review",
            "code": "executable_not_found",
            "message": "executable 'gemini' was not found",
        }
    ]
    assert result["steps"] == [
        {"step": "list", "status": "skipped"},
        {"step": "review", "status": "skipped", "items": []},
    ]
    assert marker.exists() is False


@pytest.mark.parametrize(("mode", "exit_code"), [(0o755, 0), (0o644, 126)])
def test_the_executable_resolves_on_the_path_the_step_profile_sets(
    mode: int, exit_code: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bin_dir = tmp_path / "agent-bin"
    bin_dir.mkdir()
    (bin_dir / "gemini").write_text("#!/bin/sh\nexit 97\n")
    (bin_dir / "gemini").chmod(mode)
    marker = tmp_path / "launched"
    config = audit_config(
        tmp_path,
        marker,
        '  {name="list", profile="first"},\n  {name="summarize", profile="local"},\n',
        f'[profiles.local]\nagent="gemini"\nprompt="$input"\nenv = {{ PATH = "{bin_dir}" }}\n',
    )
    assert main(["audit", "--prompt=x", "--dry-run", "--config", str(config)]) == exit_code
    err = capsys.readouterr().err
    assert err == (
        ""
        if exit_code == 0
        else "prat: workflow 'audit' cannot start: step 'summarize': "
        "executable 'gemini' cannot be executed\n"
    )


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_a_first_step_prompt_over_its_agents_limit_cannot_start(
    extra: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {},
        '[profiles.wide]\nagent="gemini"\nprompt="$input"\n'
        f'[agents.gemini]\ncommand=["{sys.executable}"]\n'
        '[workflows.big]\nsteps = [{name="g", profile="wide"}]\n',
    )
    text = "x" * 2_000_000
    assert main(["big", "--prompt", text, "--config", str(config), *extra]) == 2
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == (
        "",
        (
            "prat: workflow 'big' cannot start: step 'g': prompt is 2000000 bytes; the limit "
            f"is {argument_limit_text('Gemini')}\n"
        ),
    )


def test_dry_run_indents_a_multi_line_argument_prompt_under_its_step(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"first": "First $input"},
        '[profiles.polish]\nagent="gemini"\nprompt="Polish:\\n\\n$input"\n'
        f'[agents.gemini]\ncommand=["{sys.executable}"]\n'
        '[workflows.two]\nsteps = [{name="a", profile="first"}, {name="b", profile="polish"}]\n',
    )
    assert main(["two", "x", "--dry-run", "--config", str(config)]) == 0
    output = capsys.readouterr().out
    assert step_lines(output) == [
        "a: profile=first after=none input=upstream",
        "b: profile=polish after=a input=upstream",
    ]
    assert (
        f"  command: {shlex.quote(sys.executable)} --output-format json '--prompt=Polish:\n\n  <output of a>'\n"
        in output
    )


def test_dry_run_text_escapes_controls_in_each_steps_prompt_and_argv(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"first": "First $input"},
        '[profiles.polish]\nagent="gemini"\nprompt="Polish: $input"\n'
        f'[agents.gemini]\ncommand=["{sys.executable}"]\n'
        "[workflows.two]\n"
        'steps = [{name="a", profile="polish"}, {name="b", profile="first", after=[]}]\n',
    )
    hostile = "a\x1b]0;owned\x07\rb\u202ec"
    assert main(["two", hostile, "--dry-run", "--config", str(config)]) == 0
    output = capsys.readouterr().out
    shown = "a\\x1b]0;owned\\x07\\rb\\u202ec"
    assert (
        f"  command: {shlex.quote(sys.executable)} --output-format json '--prompt=Polish: {shown}'\n"
        in output
    )
    assert output.endswith(f"  prompt:\n    First {shown}\n")


def test_dry_run_shows_extra_material_and_stdin_together_in_the_first_step(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = chain_config(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"NOTES\ndiff\n")))
    assert main(["chain", "-f", "-", "--dry-run", "--json", "--config", str(config)]) == 0
    invocation = cast(dict[str, object], steps_of(json_result(capsys))[0]["invocation"])
    assert invocation["prompt"] == "first: NOTES\ndiff\n"


def test_a_blocked_step_without_input_reports_its_own_problem(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {},
        '[profiles.planner]\nextends="gone"\nprompt="Plan $x"\n'
        '[workflows.w]\nsteps = [{name="plan", profile="planner", input="none"}]\n',
    )
    assert main(["w", "--config", str(config)]) == 2
    assert capsys.readouterr().err == (
        f"prat: workflow 'w' cannot start: step 'plan': {config}: profiles.planner.extends: "
        "unknown profile 'gone'\n"
    )


@pytest.mark.parametrize(
    "step",
    [
        '{name="t", profile="tiny"}',
        '{name="t", profile="tiny_named", input="none", bind={x="list_of_modules"}}',
        '{name="t", profile="tiny_named", each="list_of_modules", as="x"}',
        '{name="t", profile="tiny_named", each="list_of_modules", as="x", input="none"}',
    ],
)
def test_a_step_prompt_filled_with_markers_is_not_size_checked_before_launch(
    step: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"short": "x"},
        '[profiles.tiny]\nagent="claude"\nmax_prompt=16\nprompt="$input"\n'
        '[profiles.tiny_named]\nagent="claude"\nmax_prompt=16\nprompt="$x"\n'
        f'[workflows.small]\nsteps = [{{name="list_of_modules", profile="short"}}, {step}]\n',
    )
    assert main(["small", "--json", "--config", str(config)]) == 0
    assert json_result(capsys)["status"] == "success"
    assert main(["small", "--dry-run", "--config", str(config)]) == 0
    block = capsys.readouterr().out.split("\n\nt: ")[1]
    assert "  max_prompt: 16 bytes (profiles.tiny" in block
    assert "of list_of_modules>" in block


@pytest.mark.parametrize(
    "step",
    [
        '{name="t", profile="tiny"}',
        '{name="t", profile="tiny_named", input="none", bind={x="list_of_modules"}}',
        '{name="t", profile="tiny_named", each="list_of_modules", as="x"}',
    ],
)
def test_markers_count_as_no_bytes_when_every_step_limit_is_small(
    step: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {},
        '[profiles.short]\nagent="claude"\nmax_prompt=16\nprompt="list"\n'
        '[profiles.tiny]\nagent="claude"\nmax_prompt=16\nprompt="$input"\n'
        '[profiles.tiny_named]\nagent="claude"\nmax_prompt=16\nprompt="$x"\n'
        "[workflows.small]\n"
        f'steps = [{{name="list_of_modules", profile="short", input="none"}}, {step}]\n',
    )
    assert main(["small", "--dry-run", "--config", str(config)]) == 0
    assert "  max_prompt: 16 bytes (profiles.tiny" in capsys.readouterr().out


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_a_marked_step_whose_template_alone_is_over_its_limit_cannot_start(
    extra: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "launched"
    config = workflow_config(
        tmp_path,
        {"first": f"@touch {marker}\nlist"},
        '[profiles.long]\nagent="claude"\nmax_prompt=16\n'
        'prompt="a template longer than sixteen bytes: $input"\n'
        '[workflows.w]\nsteps = [{name="a", profile="first", input="none"}, '
        '{name="b", profile="long"}]\n',
    )
    assert main(["w", "--config", str(config), *extra]) == 2
    assert capsys.readouterr().err == (
        "prat: workflow 'w' cannot start: step 'b': prompt is more than 16 bytes; the limit is "
        "16 bytes (profiles.long (local)); raise max_prompt to send more\n"
    )
    assert marker.exists() is False


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_a_root_step_prompt_over_its_own_limit_cannot_start(
    extra: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "launched"
    config = workflow_config(
        tmp_path,
        {"later": f"@touch {marker}\n$input"},
        '[profiles.tiny]\nagent="claude"\nmax_prompt=16\nprompt="$input"\n'
        '[workflows.w]\nsteps = [{name="a", profile="tiny"}, {name="b", profile="later"}]\n',
    )
    text = "x" * 100
    assert main(["w", "--prompt", text, "--config", str(config), *extra]) == 2
    assert capsys.readouterr().err == (
        "prat: workflow 'w' cannot start: step 'a': prompt is 100 bytes; the limit is 16 "
        "bytes (profiles.tiny (local)); raise max_prompt to send more\n"
    )
    assert marker.exists() is False


def test_dry_run_escapes_control_characters_in_step_header(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {"first": "param: $x"},
        '[workflows.w]\nsteps = [{name="a", profile="first", input="none"}]\n',
    )
    assert main(["w", "--dry-run", "--param", "x=a\x9b31mb\u202ec", "--config", str(config)]) == 0
    header = capsys.readouterr().out.splitlines()[0]
    assert "\x9b" not in header
    assert "\u202e" not in header
    assert "\\x9b31mb\\u202ec" in header


def test_broken_stderr_during_dry_run_step_warnings_reports_output_io_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = workflow_config(
        tmp_path,
        {"first": "ok"},
        '[profiles.warned]\nagent="claude"\nprompt="ok"\n'
        '[workflows.w]\nsteps = [{name="a", profile="warned", input="none"}]\n',
    )
    original_prepare = workflow_module._prepare_step

    def prepare_with_warning(
        prepared: supervisor_module.PreparedWorkflow,
        step: WorkflowStep,
        prepare_step: workflow_module.StepPreparer,
    ) -> PreviewParts:
        preview = original_prepare(prepared, step, prepare_step)
        return PreviewParts(preview.payload, preview.lines, preview.stdin, ("step warning",))

    class BrokenStderr:
        def isatty(self) -> bool:
            return False

        def write(self, _text: str) -> int:
            raise OSError(errno.EIO, "Input/output error")

        def flush(self) -> None:
            return None

    silenced: list[str] = []
    monkeypatch.setattr(workflow_module, "_prepare_step", prepare_with_warning)
    monkeypatch.setattr(workflow_module, "_silence_broken_stream", silenced.append)
    monkeypatch.setattr(sys, "stderr", BrokenStderr())
    assert main(["w", "--dry-run", "--json", "--config", str(config)]) == 1
    result = json_result(capsys)
    assert result["status"] == "error"
    assert result["error"] == {
        "code": "output_io_error",
        "message": "cannot write step warnings: input/output error",
    }
    assert silenced == ["stderr"]


def test_prepare_step_only_passes_dependency_markers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = workflow_config(
        tmp_path,
        {},
        '[profiles.p]\nagent="claude"\nprompt="hi"\n'
        '[profiles.tiny]\nagent="claude"\nmax_prompt=16\nprompt="$input"\n'
        "[workflows.w]\nsteps = [\n"
        '  {name="first", profile="p", input="none"},\n'
        '  {name="unrelated_long_step_name", profile="p", input="none"},\n'
        '  {name="second", profile="tiny", after=["first"]},\n'
        "]\n",
    )
    seen_markers: dict[str, tuple[str, ...]] = {}
    original_prepare = workflow_module._prepare_step

    def record_markers(
        prepared: supervisor_module.PreparedWorkflow,
        step: WorkflowStep,
        prepare_step: workflow_module.StepPreparer,
    ) -> PreviewParts:
        def wrapped(
            arguments: tuple[str, ...], text: str | None, *, markers: tuple[str, ...]
        ) -> PreviewParts:
            seen_markers[step.name] = markers
            return prepare_step(arguments, text, markers=markers)

        return original_prepare(prepared, step, wrapped)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(workflow_module, "_prepare_step", record_markers)
        assert main(["w", "--dry-run", "--config", str(config)]) == 0
    capsys.readouterr()
    assert seen_markers["second"] == ("<output of first>",)
