import errno
import fcntl
import io
import json
import os
import re
import selectors
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import replace
from itertools import pairwise
from pathlib import Path

import pytest

from adapter_helpers import DURATION, timeless
from cli_helpers import (
    CLAUDE_SUCCESS,
    UnreadInput,
    _lock_is_available,
    argument_limit,
    argument_limit_text,
    isolate_notify_env,
    write_agent,
)
from pratfall import cli as cli_module
from pratfall import runner as runner_module
from pratfall.adapters.registry import ADAPTERS
from pratfall.catalog import BY_SELECTOR
from pratfall.cli import dispatch as dispatch_module
from pratfall.cli import doctor as doctor_module
from pratfall.cli import main
from pratfall.cli import presentation as presentation_module
from pratfall.cli.presentation import _presentation_error, colour_enabled
from pratfall.config import digest, init_config
from pratfall.limits import (
    DEFAULT_MAX_PROMPT,
    STDOUT_BYTES,
    workflow_spec_bytes,
)
from pratfall.models import (
    Activity,
    ConsumedCapture,
    DecodedOutput,
    RawCapture,
    ResultError,
    Usage,
)
from pratfall.runner import ProcessResult, RunLimits


class BrokenOutput:
    def write(self, _value: str) -> int:
        raise BrokenPipeError

    def flush(self) -> None:
        pass


RED_LABEL = "\x1b[1;31mprat:\x1b[0m"


CODEX_SUCCESS = """import json, os, sys
prompt = sys.stdin.buffer.read().decode()
answer = json.dumps({"argv": sys.argv[1:], "prompt": prompt, "cwd": os.getcwd()})
print(json.dumps({"type": "thread.started", "thread_id": "fixture"}))
print(json.dumps({"type": "turn.started"}))
print(json.dumps({"type": "item.completed", "item": {"id": "answer", "type": "agent_message", "text": answer}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 3, "cached_input_tokens": 1, "output_tokens": 2}}))
print("native diagnostic", file=sys.stderr)
"""

NEW_ADAPTER_FIXTURES = {
    "gemini": """import json, sys
prompt = next(arg for arg in sys.argv if arg.startswith("--prompt=")).split("=", 1)[1]
answer = json.dumps({"argv": sys.argv[1:], "prompt": prompt})
print(json.dumps({"response": answer}))
""",
    "antigravity": """import json, sys
prompt = json.loads(sys.stdin.read())["message"]["content"]
answer = json.dumps({"argv": sys.argv[1:], "prompt": prompt})
print(json.dumps({"event": "init", "init": {"cwd": "/work"}}))
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": answer, "usage": {"input_tokens": 3, "output_tokens": 2, "thinking_tokens": 1, "cache_read_tokens": 1, "total_tokens": 5}}}))
""",
    "copilot": """import json, sys
prompt = next(arg for arg in sys.argv if arg.startswith("--prompt=")).split("=", 1)[1]
answer = json.dumps({"argv": sys.argv[1:], "prompt": prompt})
print(json.dumps({"type": "assistant.message", "data": {"messageId": "answer", "content": answer}}))
print(json.dumps({"type": "result", "timestamp": "2026-09-09T12:00:00Z", "sessionId": "id", "exitCode": 0, "usage": {"premiumRequests": 1, "totalApiDurationMs": 2, "sessionDurationMs": 3, "codeChanges": {"linesAdded": 0, "linesRemoved": 0, "filesModified": 0}}}))
""",
    "cursor": """import json, sys
prompt = sys.argv[sys.argv.index("--") + 1]
answer = json.dumps({"argv": sys.argv[1:], "prompt": prompt})
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": answer, "session_id": "id"}))
""",
    "opencode": """import json, sys
prompt = sys.stdin.read()
answer = json.dumps({"argv": sys.argv[1:], "prompt": prompt})
print(json.dumps({"type": "text", "part": {"id": "answer", "type": "text", "text": answer, "time": {"end": 1}}}))
print(json.dumps({"type": "step_finish", "part": {"id": "step", "type": "step-finish", "reason": "stop", "cost": 0.01, "tokens": {"total": 5, "input": 3, "output": 2, "reasoning": 0, "cache": {"read": 1, "write": 0}}}}))
""",
    "kiro": """import json, sys
prompt = sys.argv[sys.argv.index("--") + 1]
print(json.dumps({"argv": sys.argv[1:], "prompt": prompt}))
""",
    "openclaw": """import json, sys
prompt = sys.stdin.read()
answer = json.dumps({"argv": sys.argv[1:], "prompt": prompt})
print(json.dumps({"ok": True, "status": "ok", "final": answer, "payloads": [{"text": answer}], "usage": {"input": 3, "output": 2, "total": 5}}))
""",
    "hermes": """import json, sys
prompt = sys.stdin.read()
print(json.dumps({"argv": sys.argv[1:], "prompt": prompt}))
""",
}


@pytest.mark.usefixtures("terminal_stderr")
def test_codex_dispatch_normalizes_output_and_supports_flags_around_selector(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS, profile="quick")
    exit_code = main(
        [
            "--json",
            "--model",
            "model-id",
            "quick",
            "--effort=high",
            "--cwd",
            str(work),
            "--prompt=-do work",
            "--config",
            str(config),
            "--",
            "--sandbox=read-only",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    result = json.loads(captured.out)
    answer = json.loads(result["output"])
    assert result == {
        "schema_version": 1,
        "agent": "codex",
        "profile": "quick",
        "model": "model-id",
        "reported_models": None,
        "cost_usd": None,
        "structured_output": None,
        "status": "success",
        "output": result["output"],
        "exit_code": 0,
        "native_exit_code": 0,
        "native_signal": None,
        "native_session_id": "fixture",
        "duration_ms": result["duration_ms"],
        "usage": {
            "input_tokens": 3,
            "cached_input_tokens": 1,
            "cache_write_input_tokens": None,
            "output_tokens": 2,
            "reasoning_output_tokens": None,
        },
        "error": None,
    }
    assert answer["prompt"] == "-do work"
    assert answer["cwd"] == str(work)
    assert answer["argv"] == [
        "exec",
        "--json",
        "-",
        "--model",
        "model-id",
        "-c",
        'model_reasoning_effort="high"',
        "--sandbox=read-only",
    ]
    assert captured.err.startswith("prat: launching Codex\n")
    assert "native diagnostic\n" in captured.err
    assert re.search(rf"prat: Codex finished in {DURATION}\n", captured.err)


def test_piped_stderr_holds_only_native_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "claude", CLAUDE_SUCCESS)
    assert main(["cc", "hello", "--config", str(config)]) == 0
    assert capsys.readouterr().err == "claude diagnostic\n"


@pytest.mark.usefixtures("terminal_stderr")
def test_terminal_stderr_shows_launch_and_finish_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "claude", CLAUDE_SUCCESS)
    assert main(["cc", "hello", "--config", str(config), "--json"]) == 0
    assert re.fullmatch(
        r"prat: launching Claude Code\nclaude diagnostic\n"
        rf"prat: Claude Code finished in {DURATION}\n",
        capsys.readouterr().err,
    )


TRAILING_BREAK_FIXTURES = {
    "claude": """import json, sys
sys.stdin.read()
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "first\\nsecond\\r\\n\\n", "usage": {"input_tokens": 2, "output_tokens": 3}}))
""",
    "codex": """import json, sys
sys.stdin.read()
print(json.dumps({"type": "thread.started", "thread_id": "fixture"}))
print(json.dumps({"type": "item.completed", "item": {"id": "answer", "type": "agent_message", "text": "first\\nsecond\\r\\n\\n"}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 3, "cached_input_tokens": 1, "output_tokens": 2}}))
""",
    "antigravity": """import json, sys
sys.stdin.read()
print(json.dumps({"event": "init", "init": {"cwd": "/work"}}))
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "first\\nsecond\\r\\n\\n", "usage": {"input_tokens": 3, "output_tokens": 2, "thinking_tokens": 1, "cache_read_tokens": 1, "total_tokens": 5}}}))
""",
    "crush": """import sys
sys.stdin.read()
sys.stdout.write("first\\nsecond\\r\\n\\n")
""",
}


@pytest.mark.parametrize("agent", sorted(TRAILING_BREAK_FIXTURES))
@pytest.mark.parametrize("json_mode", [False, True])
def test_output_drops_trailing_line_breaks_for_every_agent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], agent: str, json_mode: bool
) -> None:
    config = write_agent(tmp_path, agent, TRAILING_BREAK_FIXTURES[agent])
    flags = ["--json"] if json_mode else []
    assert main([agent, "hello", "--config", str(config), *flags]) == 0
    out = capsys.readouterr().out
    if json_mode:
        assert json.loads(out)["output"] == "first\nsecond"
    else:
        assert out == "first\nsecond\n"


@pytest.mark.parametrize("terminal", [False, True])
def test_a_failed_json_run_ends_with_a_closing_line_whenever_it_printed_a_launch_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    terminal: bool,
) -> None:
    monkeypatch.setattr("pratfall.cli.presentation._stderr_is_tty", lambda: terminal)
    config = write_agent(tmp_path, "claude", "import sys\nsys.stdin.read()\nsys.exit(3)\n")
    assert main(["cc", "hello", "--config", str(config), "--json"]) == 3
    expected = (
        f"prat: launching Claude Code\n{RED_LABEL} Claude Code exited with status 3 after T\n"
        if terminal
        else ""
    )
    assert timeless(capsys.readouterr().err) == expected


def test_progress_forces_launch_and_finish_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "claude", CLAUDE_SUCCESS)
    diagnostics = tmp_path / "diagnostics.log"
    with diagnostics.open("w", encoding="utf-8") as stream:
        monkeypatch.setattr(sys, "stderr", stream)
        assert main(["cc", "hello", "--progress", "--config", str(config)]) == 0
    written = diagnostics.read_text(encoding="utf-8")
    assert "prat: launching Claude Code\n" in written
    assert re.search(rf"prat: Claude Code finished in {DURATION}\n", written)


@pytest.mark.parametrize("status_lines", [False, True])
def test_step_follows_the_parents_status_line_decision(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], status_lines: bool
) -> None:
    config = write_agent(tmp_path, "claude", CLAUDE_SUCCESS)
    arguments = ["cc", "--config", str(config)]
    spec = {
        "version": 1,
        "arguments": arguments,
        "input": "hello",
        "parent": 4242,
        "config_digest": config_digest(arguments),
        "status_lines": status_lines,
    }
    stdin = io.BytesIO(json.dumps(spec).encode("utf-8"))
    assert run_step(stdin, tmp_path) == 0
    err = capsys.readouterr().err
    assert ("prat: launching Claude Code\n" in err) is status_lines
    assert "claude diagnostic\n" in err


def test_closed_stderr_without_progress_still_runs_the_agent(tmp_path: Path) -> None:
    marker = tmp_path / "launched"
    config = write_agent(
        tmp_path,
        "codex",
        f"from pathlib import Path;Path({str(marker)!r}).touch()\n"
        + CODEX_SUCCESS.replace('print("native diagnostic", file=sys.stderr)\n', ""),
    )
    bootstrap = """
import os,sys
os.close(2)
from pratfall.cli import main
raise SystemExit(main(sys.argv[1:]))
"""
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
    }
    completed = subprocess.run(
        [sys.executable, "-c", bootstrap, "cx", "prompt", "--json", "--config", str(config)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        timeout=5,
        check=False,
    )
    assert marker.exists()
    assert completed.returncode == 0
    assert json.loads(completed.stdout)["status"] == "success"


def test_claude_text_dispatch_prints_only_final_answer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "claude", CLAUDE_SUCCESS)
    assert main(["cc", "hello", "--config", str(config)]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Claude: hello\n"
    assert "claude diagnostic" in captured.err


@pytest.mark.parametrize("json_mode", [False, True])
@pytest.mark.usefixtures("terminal_stderr")
def test_trace_copies_streaming_native_stdout_to_stderr(
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    json_mode: bool,
) -> None:
    tool = {
        "type": "item.completed",
        "item": {
            "id": "tool",
            "type": "command_execution",
            "command": "printf traced",
            "aggregated_output": "traced",
            "exit_code": 0,
        },
    }
    answer = {
        "type": "item.completed",
        "item": {"id": "answer", "type": "agent_message", "text": "done"},
    }
    completed = {
        "type": "turn.completed",
        "usage": {"input_tokens": 1, "cached_input_tokens": 0, "output_tokens": 1},
    }
    native_stdout = "\n".join(json.dumps(event) for event in (tool, answer, completed)) + "\n"
    config = write_agent(
        tmp_path,
        "codex",
        f"import sys\nsys.stdin.buffer.read()\nsys.stdout.write({native_stdout!r})\n",
    )
    arguments = ["cx", "prompt", "--trace", "--config", str(config)]
    if json_mode:
        arguments.append("--json")
    assert main(arguments) == 0
    captured = capfd.readouterr()
    result = json.loads(captured.out) if json_mode else None
    assert (result["output"] if result is not None else captured.out.rstrip()) == "done"
    assert native_stdout in captured.err
    assert captured.err.index(native_stdout) < captured.err.index("finished in ")


def test_trace_of_a_large_streaming_run_is_truncated_and_the_run_still_succeeds(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    filler = json.dumps({"type": "item.started", "item": {"id": "x", "type": "reasoning"}})
    answer = {
        "type": "item.completed",
        "item": {"id": "answer", "type": "agent_message", "text": "done"},
    }
    completed = {
        "type": "turn.completed",
        "usage": {"input_tokens": 1, "cached_input_tokens": 0, "output_tokens": 1},
    }
    tail = "\n".join(json.dumps(event) for event in (answer, completed)) + "\n"
    count = STDOUT_BYTES // (len(filler) + 1) + 1
    config = write_agent(
        tmp_path,
        "codex",
        "import sys\nsys.stdin.buffer.read()\n"
        f"sys.stdout.write(({filler!r} + '\\n') * {count} + {tail!r})\n",
    )
    assert main(["cx", "prompt", "--trace", "--json", "--config", str(config)]) == 0
    captured = capfd.readouterr()
    assert json.loads(captured.out)["output"] == "done"
    assert captured.err.endswith(f"\nprat: trace truncated at the {STDOUT_BYTES} byte limit\n")


def test_trace_copies_whole_document_native_stdout_to_stderr(
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    config = write_agent(tmp_path, "claude", CLAUDE_SUCCESS)
    assert main(["cc", "hello", "--trace", "--config", str(config)]) == 0
    captured = capfd.readouterr()
    assert captured.out == "Claude: hello\n"
    assert '"type": "result"' in captured.err
    assert '"result": "Claude: hello"' in captured.err


SURROGATE_ANSWERS = {
    "claude": '{"type":"result","subtype":"success","is_error":false,'
    '"result":"before\\ud800after","usage":{"input_tokens":1,"output_tokens":1}}',
    "cursor": '{"type":"result","subtype":"success","is_error":false,'
    '"result":"before\\ud800after"}',
    "droid": '{"type":"result","subtype":"success","is_error":false,"result":"before\\ud800after"}',
    "gemini": '{"response":"before\\ud800after"}',
    "openclaw": '{"ok":true,"status":"ok","final":"before\\ud800after","payloads":[]}',
    "reasonix": '{"type":"result","subtype":"success","is_error":false,'
    '"result":"before\\ud800after"}',
    "vibe": '[{"type":"message","role":"assistant",'
    '"content":[{"type":"text","text":"before\\ud800after"}]}]',
}


def surrogate_agent(payload: str) -> str:
    return f"import sys\nsys.stdin.buffer.read()\nsys.stdout.write({payload!r})\n"


@pytest.mark.parametrize("agent", sorted(SURROGATE_ANSWERS))
@pytest.mark.parametrize("mode", [[], ["--json"]], ids=["text", "json"])
def test_unencodable_answer_is_normalized_instead_of_crashing(
    agent: str, mode: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, agent, surrogate_agent(SURROGATE_ANSWERS[agent]))
    assert main([agent, "prompt", "--config", str(config), *mode]) == 1
    captured = capsys.readouterr()
    if mode:
        assert json.loads(captured.out)["output"] == ""
        assert json.loads(captured.out)["error"] == {
            "code": "output_encoding",
            "message": "agent output contains invalid Unicode text",
        }
    else:
        assert captured.out == ""
        closing = "prat: agent output contains invalid Unicode text after T\n"
        assert closing in timeless(captured.err)


@pytest.mark.parametrize("local_name", [".pratfile", "custom.toml"])
@pytest.mark.parametrize("mode", [[], ["--json"], ["--json", "--progress"]])
def test_run_uses_local_profile_and_global_wrapper_from_invocation_directory(
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    local_name: str,
    mode: list[str],
) -> None:
    monkeypatch.setenv("PATH", "")
    fake_config = write_agent(tmp_path, "codex", CODEX_SUCCESS, profile="work")
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text(fake_config.read_text())
    local_path = tmp_path / local_name
    local_path.write_text('version=1\n[profiles.work]\nagent="cx"\nmodel="local-model"\n')
    child = tmp_path / "child"
    child.mkdir()
    (child / ".pratfile").write_text("invalid child config")
    config_flags = [] if local_name == ".pratfile" else ["--config", local_name]
    if config_flags:
        (tmp_path / ".pratfile").write_text("invalid automatic config")
    assert main(["work", "prompt", "--cwd", str(child), *config_flags, *mode]) == 0
    captured = capfd.readouterr()
    if "--json" in mode:
        result = json.loads(captured.out)
        assert result["status"] == "success"
        assert result["model"] == "local-model"
        answer = json.loads(result["output"])
    else:
        answer = json.loads(captured.out)
    assert answer == {
        "argv": ["exec", "--json", "-", "--model", "local-model"],
        "prompt": "prompt",
        "cwd": str(child),
    }
    warning = (
        f"prat: warning: {local_path}: profile 'work' replaces the profile from {global_path}\n"
    )
    assert captured.err.count(warning) == 1
    assert "native diagnostic\n" in captured.err


@pytest.mark.parametrize(
    ("local_review", "origin", "detail"),
    [
        (
            'agent="gemini"',
            "global",
            "profiles.quick-review.effort: Gemini does not support an effort override",
        ),
        (
            'extends="quick-review"',
            "local",
            "profiles.review.extends: inheritance cycle: quick-review -> review -> quick-review",
        ),
    ],
)
def test_run_warns_about_a_replaced_parent_before_its_chain_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    local_review: str,
    origin: str,
    detail: str,
) -> None:
    global_path = tmp_path / "config-home/pratfall/config.toml"
    global_path.parent.mkdir(parents=True)
    global_path.write_text(
        'version=1\n[profiles.review]\nagent="claude"\neffort="high"\n'
        '[profiles.quick-review]\nextends="review"\neffort="low"\n',
        encoding="utf-8",
    )
    local_path = tmp_path / ".pratfile"
    local_path.write_text(f"version=1\n[profiles.review]\n{local_review}\n", encoding="utf-8")
    source = {"global": global_path, "local": local_path}[origin]
    warning = f"{local_path}: profile 'review' replaces the profile from {global_path}"
    assert main(["quick-review", "hi"]) == 2
    assert capsys.readouterr() == ("", f"prat: warning: {warning}\nprat: {source}: {detail}\n")


@pytest.mark.parametrize("flags", [[], ["--progress"]])
def test_config_warning_failure_returns_json_error_before_reading_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
) -> None:
    init_config(cwd=Path.cwd(), env=os.environ).write_text(
        'version = 1\n[profiles.simple]\nagent = "codex"\n', encoding="utf-8"
    )
    (tmp_path / ".pratfile").write_text('version=1\n[profiles.simple]\nagent="cx"\n')
    monkeypatch.setattr(sys, "stderr", BrokenOutput())
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    assert main(["simple", "-", "--json", *flags]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "output_io_error"
    assert "cannot write config warnings" in result["error"]["message"]


def test_invalid_local_config_fails_before_reading_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".pratfile").write_text("version=2\n")
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    assert main(["cx", "-", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "invalid_config"
    assert result["error"]["message"] == f"{tmp_path / '.pratfile'}: version 2: expected 1"


def test_claude_native_zero_exit_provider_failure_is_normalized(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    failure = """import json
print(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True, "errors": ["Turn limit reached."], "usage": {"input_tokens": 5, "output_tokens": 2}, "modelUsage": {"native-primary": {}, "native-helper": {}}, "total_cost_usd": 0}))
"""
    config = write_agent(tmp_path, "claude", failure)
    assert main(["cc", "prompt", "--model", "requested", "--config", str(config), "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["native_exit_code"] == 0
    assert result["status"] == "error"
    assert result["model"] == "requested"
    assert result["reported_models"] == ["native-primary", "native-helper"]
    assert result["cost_usd"] == 0
    assert result["usage"]["input_tokens"] == 5
    assert result["error"] == {"code": "provider_error", "message": "Turn limit reached."}


@pytest.mark.parametrize("agent", NEW_ADAPTER_FIXTURES)
def test_new_adapter_fake_cli_dispatches_real_protocol(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    agent: str,
) -> None:
    config = write_agent(tmp_path, agent, NEW_ADAPTER_FIXTURES[agent])
    assert main([agent, "--prompt=-exact prompt", "--config", str(config), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    answer = json.loads(result["output"])
    assert result["agent"] == agent
    assert result["status"] == "success"
    assert result["native_exit_code"] == 0
    assert answer["prompt"] == "-exact prompt"


def test_kiro_fake_cli_dispatches_model_override(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "kiro", NEW_ADAPTER_FIXTURES["kiro"])
    assert (
        main(
            [
                "kiro",
                "prompt",
                "--model",
                "claude-sonnet-4",
                "--config",
                str(config),
                "--json",
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    answer = json.loads(result["output"])
    assert result["model"] == "claude-sonnet-4"
    assert answer["argv"] == [
        "chat",
        "--no-interactive",
        "--wrap",
        "never",
        "--model",
        "claude-sonnet-4",
        "--",
        "prompt",
    ]


CURSOR_MODEL_WARNING = (
    "prat: warning: Cursor saves the model from --model as its default for later sessions\n"
)


def cursor_preview(tmp_path: Path, *model: str) -> str:
    command = [sys.executable, str(tmp_path / "cursor_fake.py"), "--print", "--output-format"]
    command += ["json", *model, "agent", "--", "hi"]
    return (
        f"command: {shlex.join(command)}\ncwd: {Path.cwd()}\ntimeout: 3600s\n"
        f"max_prompt: {argument_limit_text('Cursor')}\nfast: native\n"
        "stdin: 0 bytes\n"
    )


@pytest.mark.parametrize(
    ("arguments", "settings"),
    [
        (["cursor", "--model", "m"], ""),
        (["pinned"], '\n[profiles.pinned]\nagent="cursor"\nmodel="m"\n'),
        (["cursor"], '\n[defaults]\nmodel="m"\n'),
    ],
)
def test_cursor_model_from_any_prat_source_warns_once_beside_an_unchanged_preview(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], arguments: list[str], settings: str
) -> None:
    config = write_agent(tmp_path, "cursor", NEW_ADAPTER_FIXTURES["cursor"])
    config.write_text(config.read_text(encoding="utf-8") + settings, encoding="utf-8")
    assert main([*arguments, "hi", "--config", str(config), "--dry-run"]) == 0
    captured = capfd.readouterr()
    assert captured.out == cursor_preview(tmp_path, "--model", "m")
    assert captured.err == CURSOR_MODEL_WARNING


def test_cursor_run_without_a_prat_model_prints_no_warning(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "cursor", NEW_ADAPTER_FIXTURES["cursor"])
    assert main(["cursor", "hi", "--config", str(config), "--dry-run"]) == 0
    captured = capfd.readouterr()
    assert (captured.out, captured.err) == (cursor_preview(tmp_path), "")


def test_cursor_native_model_flag_is_refused_without_the_model_warning(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "cursor", NEW_ADAPTER_FIXTURES["cursor"])
    assert main(["cursor", "hi", "--config", str(config), "--dry-run", "--", "--model", "m"]) == 2
    assert capfd.readouterr().err == (
        "prat: arguments after --: Cursor native argument '--model': this option is controlled "
        "by prat; use a trusted executable wrapper for unsupported native arguments\n"
    )


@pytest.mark.parametrize("flags", [["--dry-run"], []])
def test_cursor_model_warning_leaves_json_stdout_one_document(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], flags: list[str]
) -> None:
    config = write_agent(tmp_path, "cursor", NEW_ADAPTER_FIXTURES["cursor"])
    arguments = ["cursor", "hi", "--model", "m", "--config", str(config), "--json", *flags]
    assert main(arguments) == 0
    captured = capfd.readouterr()
    assert json.loads(captured.out)["model"] == "m"
    assert captured.err == CURSOR_MODEL_WARNING


def test_copilot_profile_transmits_optional_variadic_native_arguments(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    native_args = [
        "--available-tools",
        "--allow-tool",
        "shell(git status)",
        "write",
        "--deny-url=https://example.com",
        "--no-color",
    ]
    config = write_agent(
        tmp_path,
        "copilot",
        NEW_ADAPTER_FIXTURES["copilot"],
        profile="permissions",
        settings=f"native_args={json.dumps(native_args)}\n",
    )
    assert main(["permissions", "prompt", "--config", str(config), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert json.loads(result["output"])["argv"] == [
        "--output-format=json",
        *native_args,
        "--prompt=prompt",
    ]


def test_gemini_explicit_provider_timeout_maps_to_124(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture = """import json
print(json.dumps({"response": "partial", "error": {"type": "TimeoutError", "message": "provider timed out"}}))
"""
    config = write_agent(tmp_path, "gemini", fixture)
    assert main(["gm", "prompt", "--config", str(config), "--json"]) == 124
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "timeout"
    assert result["output"] == "partial"
    assert result["error"] == {"code": "timeout", "message": "provider timed out"}


def test_openclaw_native_timeout_maps_to_124_and_preserves_partial_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture = """import json, sys
print(json.dumps({"ok": False, "status": "timeout", "final": "partial", "payloads": [{"text": "partial"}], "error": {"message": "native deadline", "kind": "timeout"}}))
sys.exit(2)
"""
    config = write_agent(tmp_path, "openclaw", fixture)
    assert main(["claw", "prompt", "--config", str(config), "--json"]) == 124
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "timeout"
    assert result["native_exit_code"] == 2
    assert result["output"] == "partial"
    assert result["error"] == {"code": "timeout", "message": "native deadline"}


def test_codex_outer_timeout_preserves_completed_message_and_cleans_fake(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    lock_path = tmp_path / "fake.lock"
    ready_path = tmp_path / "fake.ready"
    pid_path = tmp_path / "fake.pid"
    fixture = f"""import fcntl, json, os, time
from pathlib import Path
lock = open({str(lock_path)!r}, "wb")
fcntl.flock(lock, fcntl.LOCK_EX)
Path({str(pid_path)!r}).write_text(str(os.getpid()))
Path({str(ready_path)!r}).write_text("ready")
print(json.dumps({{"type": "turn.started"}}), flush=True)
print(json.dumps({{"type": "item.completed", "item": {{"id": "answer", "type": "agent_message", "text": "partial"}}}}), flush=True)
time.sleep(30)
"""
    config = write_agent(tmp_path, "codex", fixture)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    cleaned = False
    try:
        assert main(["cx", "prompt", "--timeout", "1", "--config", str(config), "--json"]) == 124
        result = json.loads(capsys.readouterr().out)
        assert ready_path.read_text(encoding="utf-8") == "ready"
        assert result["status"] == "timeout"
        assert result["output"] == "partial"
        assert result["error"] == {
            "code": "timeout",
            "message": "Codex exceeded the 1 second timeout",
        }
        with lock_path.open("a+b") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                cleaned = False
            else:
                cleaned = True
                fcntl.flock(stream, fcntl.LOCK_UN)
        assert cleaned
    finally:
        if not cleaned and pid_path.exists():
            pid = int(pid_path.read_text(encoding="utf-8"))
            with suppress(ProcessLookupError):
                os.killpg(pid, signal.SIGKILL)
            with suppress(ChildProcessError):
                os.waitpid(pid, 0)


@pytest.mark.parametrize(
    ("agent", "native_argument"),
    [
        ("gemini", "--output-format=text"),
        ("antigravity", "--input-format=text"),
        ("copilot", "--prompt=native"),
        ("cursor", "--workspace=/elsewhere"),
        ("opencode", "--variant=native"),
        ("kiro", "--wrap=always"),
        ("openclaw", "--state-dir=/tmp/state"),
        ("hermes", "--query=native"),
    ],
)
def test_new_adapter_native_arguments_fail_the_profile_on_use(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    agent: str,
    native_argument: str,
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    with config.open("a", encoding="utf-8") as stream:
        stream.write(
            f'\n[profiles.bad]\nagent="{agent}"\nnative_args=[{json.dumps(native_argument)}]\n'
        )
    assert main(["cx", "prompt", "--config", str(config), "--dry-run", "--json"]) == 0
    capsys.readouterr()
    assert main(["bad", "prompt", "--config", str(config), "--dry-run", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "invalid_arguments"
    assert "profiles.bad.native_args" in result["error"]["message"]
    assert "controlled by prat" in result["error"]["message"]


def test_config_validation_checks_openclaw_fallback_model_dependency(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    with config.open("a", encoding="utf-8") as stream:
        stream.write(
            '\n[profiles.bad]\nagent="openclaw"\nnative_args=["--fallback", "provider/backup"]\n'
        )
    assert main(["config", "validate", "--config", str(config), "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "invalid_arguments"
    assert "profiles.bad.native_args" in result["error"]["message"]
    assert result["error"]["message"].endswith(
        "OpenClaw native argument '--fallback': needs a model; set --model or model"
    )


def test_stdin_prompt_is_read_once_as_utf8(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"multi\nline")))
    assert main(["cx", "-", "--config", str(config), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert json.loads(result["output"])["prompt"] == "multi\nline"


def test_redirected_stdin_is_the_implicit_prompt_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO("implicit café\n".encode())))
    assert main(["cx", "--config", str(config), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert json.loads(result["output"])["prompt"] == "implicit café\n"


@pytest.mark.parametrize("agent", ["codex", "gemini"])
@pytest.mark.parametrize(
    ("flags", "prompt"),
    [([], "times 5"), (["--context", "-"], "# Context: stdin\n\n3\n\n\ntimes 5")],
)
def test_piped_stdin_reaches_native_agent_only_through_stdin_context(
    tmp_path: Path, agent: str, flags: list[str], prompt: str
) -> None:
    config = write_agent(
        tmp_path, agent, CODEX_SUCCESS if agent == "codex" else NEW_ADAPTER_FIXTURES[agent]
    )
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pratfall",
            agent,
            "times 5",
            *flags,
            "--config",
            str(config),
            "--json",
        ],
        input=b"3\n",
        capture_output=True,
        cwd=tmp_path,
        env={
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        },
        timeout=10,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["status"] == "success"
    assert json.loads(result["output"])["prompt"] == prompt


def test_stdin_context_dry_run_counts_all_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", "raise SystemExit('must not launch')")
    monkeypatch.setattr(sys, "stdin", io.BytesIO("雪".encode()))
    arguments = ["cx", "--context", "-", "times 5", "--config", str(config), "--dry-run", "--json"]
    assert main(arguments) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["stdin_bytes"] == len("# Context: stdin\n\n雪\n\ntimes 5".encode())


@pytest.mark.parametrize(
    "source", [["times 5"], ["--prompt", "times 5"], ["-f", "prompt.md"], ["-t", "work", "x"]]
)
def test_explicit_prompt_source_leaves_stdin_unread(
    source: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_agent(tmp_path, "codex", "raise SystemExit('must not launch')")
    with config.open("a", encoding="utf-8") as stream:
        stream.write('\n[templates.work]\nprompt="Review $input"\n')
    (tmp_path / "prompt.md").write_text("times 5", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    assert main(["cx", *source, "--config", str(config), "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["stdin_bytes"] == len(
        "Review x" if "-t" in source else "times 5"
    )


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (["--context", "-", "--context=-", "task"], "--context - can be given once"),
        (["--context", "-", "-"], "--context -: standard input is already the prompt"),
        (["--context", "-", "-f", "-"], "--context -: standard input is already the prompt"),
        (["--context", "-"], "--context - reads standard input; give the prompt as text"),
    ],
)
def test_stdin_context_conflicts_fail_before_reading(
    source: list[str],
    message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_agent(tmp_path, "codex", "raise SystemExit('must not launch')")
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    assert main(["cx", *source, "--config", str(config), "--dry-run", "--json"]) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "invalid_arguments"
    assert error["message"].startswith(message)


@pytest.mark.parametrize("flags", [["-t", "work"], ["-e"]])
def test_stdin_context_leaves_the_task_absent_for_templates_and_edit(
    flags: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    with config.open("a", encoding="utf-8") as stream:
        stream.write('\n[templates.work]\nprompt="Review this"\n')
    monkeypatch.setattr(sys, "stdin", io.BytesIO(b"diff"))
    monkeypatch.setattr(dispatch_module, "edit_prompt", lambda draft, *_: draft + b"!")
    assert main(["cx", "--context", "-", *flags, "--config", str(config), "--json"]) == 0
    prompt = json.loads(json.loads(capsys.readouterr().out)["output"])["prompt"]
    assert prompt == (
        "# Context: stdin\n\ndiff\n\nReview this"
        if "-t" in flags
        else "# Context: stdin\n\ndiff\n\n!"
    )


@pytest.mark.parametrize("form", ["short", "long", "equals"])
def test_file_prompt_forms_preserve_unicode_and_newlines(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    form: str,
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    prompt_file = tmp_path / "prompt file.md"
    prompt_file.write_bytes("first\n雪\n".encode())
    monkeypatch.chdir(tmp_path)
    if form == "short":
        source = ["-f", prompt_file.name]
    elif form == "long":
        source = ["--file", prompt_file.name]
    else:
        source = [f"--file={prompt_file.name}"]
    arguments = [*source, "cx"] if form == "short" else ["cx", *source]
    assert main([*arguments, "--config", str(config), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert json.loads(result["output"])["prompt"] == "first\n雪\n"


@pytest.mark.parametrize(
    ("source", "prompt"),
    [
        (["--prompt", "hi"], "hi"),
        (["--prompt=hi"], "hi"),
        (["--prompt", "-"], "-"),
        (["--prompt=-x"], "-x"),
    ],
)
def test_prompt_flag_takes_its_text_in_both_forms(
    source: list[str], prompt: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    assert main(["cx", *source, "--config", str(config), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert json.loads(result["output"])["prompt"] == prompt


def test_file_dash_reads_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"file dash\n")))
    assert main(["cx", "--file", "-", "--config", str(config), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert json.loads(result["output"])["prompt"] == "file dash\n"


def test_explicit_file_leaves_redirected_stdin_to_the_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_text("chosen", encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    assert main(["cx", "--file", str(prompt_file), "--config", str(config), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert json.loads(result["output"])["prompt"] == "chosen"


def test_relative_prompt_file_uses_invocation_directory_not_run_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    invocation = tmp_path / "invocation"
    run_cwd = tmp_path / "work"
    invocation.mkdir()
    run_cwd.mkdir()
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    (invocation / "prompt.md").write_text("from invocation", encoding="utf-8")
    monkeypatch.chdir(invocation)
    assert (
        main(
            [
                "cx",
                "--file",
                "prompt.md",
                "--cwd",
                str(run_cwd),
                "--config",
                str(config),
                "--json",
            ]
        )
        == 0
    )
    answer = json.loads(json.loads(capsys.readouterr().out)["output"])
    assert answer == {"argv": answer["argv"], "prompt": "from invocation", "cwd": str(run_cwd)}


def test_file_and_context_values_expand_tilde_after_an_equals_sign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "p.md").write_text("task", encoding="utf-8")
    (tmp_path / "c.md").write_text("notes", encoding="utf-8")
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    arguments = ["cx", "--file=~/p.md", "--context=~/c.md", "--config", str(config), "--json"]
    assert main(arguments) == 0
    answer = json.loads(json.loads(capsys.readouterr().out)["output"])
    context = json.dumps(str(tmp_path / "c.md"))
    assert answer["prompt"] == f"# Context: {context}\n\nnotes\n\ntask"


def test_run_paths_expand_tilde_from_the_run_environment(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "envhome"
    (home / "work").mkdir(parents=True)
    (home / "extra").mkdir()
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    arguments = ["cx", "hi", "--cwd=~/work", "--add-dir=~/extra", "--config", str(config), "--json"]
    environ = {**os.environ, "HOME": str(home)}
    assert dispatch_module._run_command(arguments, tmp_path, environ) == 0
    answer = json.loads(json.loads(capsys.readouterr().out)["output"])
    assert answer["cwd"] == str(home / "work")
    assert answer["argv"][answer["argv"].index("--add-dir") + 1] == str(home / "extra")


def test_symlink_to_regular_prompt_file_works(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    target = tmp_path / "target.md"
    target.write_text("through symlink", encoding="utf-8")
    prompt_file = tmp_path / "prompt link.md"
    prompt_file.symlink_to(target)
    assert main(["cx", "-f", str(prompt_file), "--config", str(config), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert json.loads(result["output"])["prompt"] == "through symlink"


def test_valid_file_is_fully_validated_by_dry_run_without_launching(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "launched"
    config = write_agent(
        tmp_path, "codex", f"from pathlib import Path;Path({str(marker)!r}).touch()"
    )
    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_text("dry café\n", encoding="utf-8")
    assert (
        main(["cx", "--file", str(prompt_file), "--config", str(config), "--dry-run", "--json"])
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["stdin_bytes"] == len("dry café\n".encode())
    assert not marker.exists()


def test_native_file_after_separator_is_not_a_prompt_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture = """import json, sys
prompt = sys.stdin.read()
answer = json.dumps({"argv": sys.argv[1:], "prompt": prompt})
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": answer, "usage": {"input_tokens": 1, "output_tokens": 1}}))
"""
    config = write_agent(tmp_path, "claude", fixture)
    assert (
        main(
            [
                "cc",
                "wrapper prompt",
                "--config",
                str(config),
                "--json",
                "--",
                "--file",
                "native path.md",
            ]
        )
        == 0
    )
    answer = json.loads(json.loads(capsys.readouterr().out)["output"])
    assert answer["prompt"] == "wrapper prompt"
    assert answer["argv"][-2:] == ["--file", "native path.md"]


@pytest.mark.parametrize(
    ("sources", "given"),
    [
        (["inline", "--file", "prompt.md"], "--file and a prompt word"),
        (["--file", "one.md", "-f", "two.md"], "--file and -f"),
        (["inline", "--prompt=other"], "--prompt and a prompt word"),
        (["--prompt", "a", "--file", "b.md"], "--prompt and --file"),
        (["-", "--file=-"], "--file and a prompt word"),
    ],
)
def test_prompt_source_conflicts_are_normalized_without_opening_input(
    sources: list[str],
    given: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    assert main(["cx", *sources, "--dry-run", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "error"
    assert result["exit_code"] == 2
    assert result["error"] == {
        "code": "invalid_arguments",
        "message": f"provide exactly one prompt source; got {given}",
    }


@pytest.mark.parametrize("source", [[], ["-"], ["--file", "-"]])
@pytest.mark.parametrize(
    "case",
    [
        ("codex", ["--cwd=missing"], "--cwd: does not exist: "),
        ("codex", ["--", "--model", "x"], "this option is controlled by prat"),
        (
            "openclaw",
            ["--", "--fallback", "x"],
            "'--fallback': needs a model; set --model or model",
        ),
    ],
)
def test_invalid_run_options_are_rejected_before_reading_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: list[str],
    case: tuple[str, list[str], str],
) -> None:
    agent, options, message = case
    marker = tmp_path / "launched"
    config = write_agent(tmp_path, agent, f"from pathlib import Path;Path({str(marker)!r}).touch()")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    assert main([agent, *source, "--config", str(config), "--json", *options]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "invalid_arguments"
    assert message in result["error"]["message"]
    assert result["native_exit_code"] is None
    assert not marker.exists()


def test_terminal_without_prompt_is_an_actionable_usage_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "stdin", UnreadInput(terminal=True))
    assert main(["cx", "--dry-run", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "invalid_arguments"
    assert "--file PATH" in result["error"]["message"]
    assert "redirected standard input" in result["error"]["message"]


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        (b"", "empty or whitespace-only"),
        (" \n\t\u2003".encode(), "empty or whitespace-only"),
        (b"nul\0byte", "NUL"),
        (b"\xff", "not valid UTF-8"),
        (
            b"x" * (DEFAULT_MAX_PROMPT + 1),
            "prompt is 4194305 bytes; the limit is 4 MiB (built-in default); raise max_prompt to send more",
        ),
    ],
)
def test_invalid_file_content_is_normalized_and_dry_run_does_not_launch(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    contents: bytes,
    message: str,
) -> None:
    marker = tmp_path / "launched"
    config = write_agent(
        tmp_path, "codex", f"from pathlib import Path;Path({str(marker)!r}).touch()"
    )
    prompt_file = tmp_path / "prompt.bin"
    prompt_file.write_bytes(contents)
    assert (
        main(["cx", "--file", str(prompt_file), "--config", str(config), "--dry-run", "--json"])
        == 2
    )
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "invalid_arguments"
    assert message in result["error"]["message"]
    assert not marker.exists()


@pytest.mark.parametrize("kind", ["missing", "directory", "fifo"])
def test_invalid_named_file_is_rejected_without_launching(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    marker = tmp_path / "launched"
    config = write_agent(
        tmp_path, "codex", f"from pathlib import Path;Path({str(marker)!r}).touch()"
    )
    prompt_file = tmp_path / kind
    if kind == "directory":
        prompt_file.mkdir()
    elif kind == "fifo":
        os.mkfifo(prompt_file)
    assert main(["cx", "-f", str(prompt_file), "--config", str(config), "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "invalid_arguments"
    assert "prompt file" in result["error"]["message"].lower()
    assert not marker.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads files without read permission")
def test_unreadable_prompt_file_is_normalized(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prompt_file = tmp_path / "unreadable.md"
    prompt_file.write_text("secret", encoding="utf-8")
    prompt_file.chmod(0)
    try:
        assert main(["cx", "--file", str(prompt_file), "--dry-run", "--json"]) == 2
        result = json.loads(capsys.readouterr().out)
        assert result["error"]["code"] == "invalid_arguments"
        assert result["error"]["message"] == (
            f"--file: cannot open prompt file {prompt_file}: permission denied"
        )
    finally:
        prompt_file.chmod(0o600)


def test_closed_stdin_is_a_normalized_input_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stream = io.BytesIO(b"prompt")
    stream.close()
    monkeypatch.setattr(sys, "stdin", stream)
    assert main(["cx", "-", "--dry-run", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "invalid_arguments"
    assert "cannot read standard input" in result["error"]["message"]


def test_stdin_closed_before_startup_is_normalized_and_explicit_sources_work(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "native-launched"
    config = write_agent(
        tmp_path,
        "codex",
        f"from pathlib import Path;Path({str(marker)!r}).touch()\n{CODEX_SUCCESS}",
    )
    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_text("file prompt", encoding="utf-8")
    base = [
        "/bin/sh",
        "-c",
        'exec 0<&-; exec "$@"',
        "closed-stdin-probe",
        sys.executable,
        "-m",
        "pratfall",
    ]
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
    }

    for source in ([], ["-"], ["--file", "-"]):
        completed = subprocess.run(
            [*base, "cx", *source, "--config", str(config), "--json"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            check=False,
            timeout=10,
        )
        result = json.loads(completed.stdout)
        assert completed.returncode == result["exit_code"] == 2
        assert result["status"] == "error"
        assert result["error"]["code"] == "invalid_arguments"
        assert "cannot read standard input" in result["error"]["message"]
        assert completed.stdout.count(b"\n") == 1
        assert b"Traceback" not in completed.stderr
        assert not marker.exists()

    for source, expected in (
        (["inline prompt"], "inline prompt"),
        (["--file", str(prompt_file)], "file prompt"),
    ):
        completed = subprocess.run(
            [*base, "cx", *source, "--config", str(config), "--json"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            check=False,
            timeout=10,
        )
        result = json.loads(completed.stdout)
        assert completed.returncode == result["exit_code"] == 0
        assert result["status"] == "success"
        assert json.loads(result["output"])["prompt"] == expected
        assert marker.exists()
        marker.unlink()


@pytest.mark.parametrize("chosen", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("source", [[], ["--context", "-", "times 5"]])
def test_signal_while_reading_stdin_is_normalized_without_spawning(
    tmp_path: Path, chosen: signal.Signals, source: list[str]
) -> None:
    marker = tmp_path / "launched"
    ready = tmp_path / "input-handlers-ready"
    config = write_agent(
        tmp_path, "codex", f"from pathlib import Path;Path({str(marker)!r}).touch()"
    )
    bootstrap = """
import sys
from pathlib import Path

from pratfall import prompt_input
from pratfall.cli import main

original_read = prompt_input._read_stdin

def ready_read(*arguments, **options):
    Path(sys.argv[1]).touch()
    return original_read(*arguments, **options)

prompt_input._read_stdin = ready_read
raise SystemExit(main(sys.argv[2:]))
"""
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
    }
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            bootstrap,
            str(ready),
            "cx",
            *source,
            "--config",
            str(config),
            "--json",
        ],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists(), "child did not install input signal handlers"
        process.send_signal(chosen)
        stdout, stderr = process.communicate(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate()
    assert process.returncode == 128 + chosen
    result = json.loads(stdout)
    assert result["status"] == "interrupted"
    assert result["exit_code"] == 128 + chosen
    assert result["error"] == {
        "code": "interrupted",
        "message": f"interrupted by {chosen.name} (signal {int(chosen)})",
    }
    assert stdout.count(b"\n") == 1
    assert stderr == b""
    assert not marker.exists()


def test_prompt_option_can_pass_a_literal_dash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    assert main(["cx", "--prompt=-", "--config", str(config), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert json.loads(result["output"])["prompt"] == "-"


@pytest.mark.parametrize("extract", [False, True])
def test_dry_run_is_a_single_versioned_preview_and_does_not_launch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extract: bool
) -> None:
    code = "raise SystemExit('must not launch')"
    config = write_agent(
        tmp_path,
        "codex",
        code,
        profile="safe",
        settings='model="configured"\nnative_args=["--sandbox", "workspace-write"]\n',
    )
    flags = ["--extract"] if extract else []
    assert main(["--dry-run", "safe", "prompt", "--config", str(config), "--json", *flags]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == {
        "schema_version": 1,
        "dry_run": True,
        "agent": "codex",
        "profile": "safe",
        "model": "configured",
        "fast": None,
        "argv": [
            sys.executable,
            str(tmp_path / "codex_fake.py"),
            "exec",
            "--json",
            "-",
            "--model",
            "configured",
            "--sandbox",
            "workspace-write",
        ],
        "cwd": str(Path.cwd()),
        "timeout": 3600.0,
        "max_prompt": 4194304,
        "stdin_bytes": 6,
        "prompt": "prompt",
    }
    assert (
        main(["safe", "prompt", "--config", str(config), "--dry-run", "--json", "--", "--oss"]) == 0
    )
    appended = json.loads(capsys.readouterr().out)
    assert appended["argv"][-3:] == ["--sandbox", "workspace-write", "--oss"]


REVIEW_TEMPLATE = 'version=1\n[templates.review]\nprompt="Review this change:\\n\\n$input"\n'


@pytest.mark.usefixtures("installed_agents")
def test_dry_run_ends_with_the_prompt_a_stdin_agent_receives(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(REVIEW_TEMPLATE, encoding="utf-8")
    rendered = "Review this change:\n\ndiff --git a/x b/x\n"
    for json_mode in (False, True):
        monkeypatch.setattr(sys, "stdin", io.StringIO("diff --git a/x b/x\n"))
        flags = ["--json"] if json_mode else []
        assert main(["cc", "-t", "review", "--dry-run", *flags, "--config", str(config)]) == 0
        output = capsys.readouterr().out
        if json_mode:
            result = json.loads(output)
            assert (result["prompt"], result["stdin_bytes"]) == (rendered, 40)
        else:
            assert output.endswith(f"stdin: 40 bytes\nprompt:\n{rendered}\n")


@pytest.mark.usefixtures("installed_agents")
def test_dry_run_gives_an_argument_agent_prompt_only_in_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(REVIEW_TEMPLATE, encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO("diff --git a/x b/x\n"))
    assert main(["gm", "-t", "review", "--dry-run", "--config", str(config)]) == 0
    assert capsys.readouterr().out.endswith("\nstdin: 0 bytes\n")
    monkeypatch.setattr(sys, "stdin", io.StringIO("diff --git a/x b/x\n"))
    assert main(["gm", "-t", "review", "--dry-run", "--json", "--config", str(config)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert f"--prompt={result['prompt']}" == result["argv"][-1]
    assert result["prompt"] == "Review this change:\n\ndiff --git a/x b/x\n"


HOSTILE_PROMPT = "a\x1b]0;owned\x07\rb\u202ec\x9b\nnext\tline"
SHOWN_PROMPT = "a\\x1b]0;owned\\x07\\rb\\u202ec\\x9b\nnext\tline"


@pytest.mark.usefixtures("installed_agents")
def test_dry_run_text_escapes_controls_in_the_prompt_and_argv(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["cc", HOSTILE_PROMPT, "--dry-run"]) == 0
    assert capsys.readouterr().out.endswith(f"\nprompt:\n{SHOWN_PROMPT}\n")
    assert main(["gm", HOSTILE_PROMPT, "--dry-run"]) == 0
    assert capsys.readouterr().out.startswith(
        f"command: gemini --output-format json '--prompt={SHOWN_PROMPT}'\n"
    )


@pytest.mark.parametrize(
    ("profile_args", "typed", "detail"),
    [
        ('["--sandbox", "workspace-write"]', ["--help"], "'--help'"),
        ('["--zz"]', ["value"], "if it is the value of --zz"),
    ],
)
def test_combined_native_arguments_name_the_command_line_for_a_rejected_typed_flag(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    profile_args: str,
    typed: list[str],
    detail: str,
) -> None:
    config = write_agent(
        tmp_path, "codex", CODEX_SUCCESS, profile="safe", settings=f"native_args={profile_args}\n"
    )
    arguments = ["safe", "hi", "--config", str(config), "--dry-run", "--json", "--", *typed]
    assert main(arguments) == 2
    message = json.loads(capsys.readouterr().out)["error"]["message"]
    assert message.startswith("arguments after --: Codex native argument ")
    assert detail in message


def test_a_profile_native_flag_that_a_command_line_option_controls_names_the_profile(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(
        tmp_path, "amp", CODEX_SUCCESS, profile="quick", settings='native_args=["--fast"]\n'
    )
    arguments = ["quick", "hi", "--fast", "--config", str(config), "--dry-run", "--json"]
    assert main([*arguments, "--", "--zz"]) == 2
    message = json.loads(capsys.readouterr().out)["error"]["message"]
    assert message.startswith(f"{config}: profiles.quick.native_args: Amp native argument '--fast'")


CLAUDE_ENV = """import json, os, sys
sys.stdin.buffer.read()
names = ("HOME_COPY", "EMPTY", "SHARED", "OVER")
answer = json.dumps({name: os.environ.get(name) for name in names})
usage = {"input_tokens": 1, "output_tokens": 1}
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": answer, "usage": usage}))
"""


def env_config(tmp_path: Path, settings: str) -> Path:
    config = write_agent(tmp_path, "claude", CLAUDE_ENV, profile="work", settings=settings)
    config.write_text(
        config.read_text().replace(
            "version=1\n", 'version=1\n[defaults]\nenv = { SHARED = "d", OVER = "default" }\n'
        ),
        encoding="utf-8",
    )
    return config


def test_profile_env_reaches_the_agent_with_variables_expanded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", "/home/someone")
    config = env_config(
        tmp_path, 'env = { HOME_COPY = "${HOME}/x", EMPTY = "", OVER = "profile" }\n'
    )
    assert main(["work", "hi", "--config", str(config)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "HOME_COPY": "/home/someone/x",
        "EMPTY": "",
        "SHARED": "d",
        "OVER": "profile",
    }


def test_profile_env_previews_names_without_values(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SECRET_SOURCE", "sk-or-test")
    config = env_config(tmp_path, 'env = { HOME_COPY = "${SECRET_SOURCE}" }\n')
    assert main(["work", "hi", "--config", str(config), "--dry-run"]) == 0
    text = capsys.readouterr().out
    assert text.splitlines()[1] == "env: SHARED, OVER, HOME_COPY"
    assert main(["work", "hi", "--config", str(config), "--dry-run", "--json"]) == 0
    preview = capsys.readouterr().out
    assert json.loads(preview)["env_names"] == ["SHARED", "OVER", "HOME_COPY"]
    assert "sk-or-test" not in text + preview


def test_profile_env_shows_names_in_listings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = env_config(tmp_path, 'env = { HOME_COPY = "hidden-value" }\n')
    assert main(["list", "profiles", "--json", "--config", str(config)]) == 0
    listing = capsys.readouterr().out
    assert json.loads(listing)["profiles"][0]["options"]["env"] == ["SHARED", "OVER", "HOME_COPY"]
    assert main(["help", "work", "--config", str(config)]) == 0
    page = capsys.readouterr().out
    assert ["env", '["SHARED",', '"OVER",', '"HOME_COPY"]', "profiles.work", "(local)"] in [
        line.split() for line in page.splitlines()
    ]
    assert "hidden-value" not in listing + page


def test_profile_env_with_an_unset_variable_fails_naming_the_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PRAT_TEST_UNSET", raising=False)
    config = env_config(tmp_path, 'env = { HOME_COPY = "${PRAT_TEST_UNSET}" }\n')
    assert main(["work", "hi", "--config", str(config), "--dry-run"]) == 2
    assert capsys.readouterr().err == (
        f"prat: {config}: profiles.work.env.HOME_COPY: ${{PRAT_TEST_UNSET}} is not set in "
        "prat's environment\n"
    )
    assert main(["cc", "hi", "--config", str(config), "--dry-run"]) == 0


def test_profile_env_for_a_variable_prat_sets_fails_on_use(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(
        tmp_path, "kilo", CODEX_SUCCESS, profile="k", settings='env = { KILO_NO_DAEMON = "0" }\n'
    )
    assert main(["k", "hi", "--config", str(config), "--dry-run"]) == 2
    assert capsys.readouterr().err == (
        f"prat: {config}: profiles.k.env.KILO_NO_DAEMON: prat sets KILO_NO_DAEMON for Kilo; "
        "remove it from env\n"
    )


OPENROUTER_MODEL = "openai/gpt-6.2-sol"
CODEX_OPENROUTER = [
    "-c",
    'model_provider="openrouter"',
    "-c",
    'model_providers.openrouter.name="openrouter"',
    "-c",
    'model_providers.openrouter.base_url="https://openrouter.ai/api/v1"',
    "-c",
    'model_providers.openrouter.env_key="OPENROUTER_API_KEY"',
    "-c",
    'model_providers.openrouter.wire_api="responses"',
]


@pytest.mark.usefixtures("opencode_one_on_path")
@pytest.mark.parametrize(
    ("agent", "argv"),
    [
        ("cc", ["claude", "-p", "--output-format", "json", "--model", OPENROUTER_MODEL]),
        ("cx", ["codex", "exec", "--json", "-", *CODEX_OPENROUTER, "--model", OPENROUTER_MODEL]),
        (
            "oc",
            ["opencode", "run", "--format", "json", "--model", f"openrouter/{OPENROUTER_MODEL}"],
        ),
        ("kilo", ["kilo", "run", "--format", "json", "--model", f"openrouter/{OPENROUTER_MODEL}"]),
        ("pi", ["pi", "--print", "--mode", "json", "--model", f"openrouter/{OPENROUTER_MODEL}"]),
        (
            "openclaw",
            [
                "openclaw",
                "agent",
                "exec",
                "--json",
                "--message-file",
                "-",
                "--model",
                f"openrouter/{OPENROUTER_MODEL}",
                "--timeout",
                "3600",
            ],
        ),
        (
            "goose",
            [
                "goose",
                "run",
                "--quiet",
                "--no-session",
                "--output-format",
                "json",
                "--instructions",
                "-",
                "--provider",
                "openrouter",
                "--model",
                OPENROUTER_MODEL,
            ],
        ),
        (
            "hermes",
            [
                "hermes",
                "chat",
                "--oneshot",
                "--quiet",
                "--query-file",
                "-",
                "--provider",
                "openrouter",
                "--model",
                OPENROUTER_MODEL,
            ],
        ),
    ],
)
@pytest.mark.usefixtures("installed_agents")
def test_openrouter_provider_maps_to_each_agent(
    agent: str,
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    arguments = [agent, "--provider", "openrouter", "--model", OPENROUTER_MODEL, "hi"]
    assert main([*arguments, "--dry-run", "--json"]) == 0
    preview = capsys.readouterr().out
    assert json.loads(preview)["argv"] == argv
    assert "sk-or-test" not in preview


@pytest.mark.usefixtures("installed_agents")
def test_openrouter_on_claude_sets_three_variables_shown_by_name_only(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    assert main(["cc", "--provider", "openrouter", "hi", "--dry-run"]) == 0
    text = capsys.readouterr().out
    assert (
        text.splitlines()[1] == "env: ANTHROPIC_BASE_URL, ANTHROPIC_AUTH_TOKEN, ANTHROPIC_API_KEY"
    )
    assert main(["cc", "--provider", "openrouter", "hi", "--dry-run", "--json"]) == 0
    preview = capsys.readouterr().out
    assert json.loads(preview)["env_names"] == [
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_API_KEY",
    ]
    assert "sk-or-test" not in text + preview


CLAUDE_PROVIDER_ENV = """import json, os, sys
sys.stdin.buffer.read()
names = ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")
answer = json.dumps({name: os.environ.get(name) for name in names})
usage = {"input_tokens": 1, "output_tokens": 1}
document = {"type": "result", "subtype": "success", "is_error": False, "result": answer}
print(json.dumps({**document, "usage": usage, "total_cost_usd": 0.5}))
"""


def test_openrouter_on_claude_passes_the_key_and_reports_no_cost(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "inherited")
    config = write_agent(tmp_path, "claude", CLAUDE_PROVIDER_ENV)
    assert main(["cc", "--provider", "openrouter", "hi", "--json", "--config", str(config)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert json.loads(result["output"]) == {
        "ANTHROPIC_BASE_URL": "https://openrouter.ai/api",
        "ANTHROPIC_AUTH_TOKEN": "sk-or-test",
        "ANTHROPIC_API_KEY": "",
    }
    assert result["cost_usd"] is None
    assert main(["cc", "hi", "--json", "--config", str(config)]) == 0
    assert json.loads(capsys.readouterr().out)["cost_usd"] == 0.5


@pytest.mark.parametrize("agent", ["cc", "cx"])
@pytest.mark.parametrize("key", [None, ""])
def test_openrouter_without_a_key_fails_before_launch_naming_the_variable(
    agent: str,
    key: str | None,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if key is None:
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    else:
        monkeypatch.setenv("OPENROUTER_API_KEY", key)
    label = {"cc": "Claude Code", "cx": "Codex"}[agent]
    assert main([agent, "--provider", "openrouter", "hi", "--dry-run"]) == 2
    assert capsys.readouterr().err == (
        f"prat: --provider 'openrouter': {label} needs OPENROUTER_API_KEY set to your OpenRouter "
        "key in prat's environment or the profile's env\n"
    )


PROFILE_KEY_SETTINGS = (
    'provider="openrouter"\nmodel="openai/gpt-6.2-sol"\n'
    'env = { OPENROUTER_API_KEY = "${OR_WORK}" }\n'
)


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_openrouter_key_from_the_profile_env_satisfies_the_check_by_name_only(
    agent: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("OR_WORK", "sk-or-test")
    config = write_agent(
        tmp_path, agent, CODEX_SUCCESS, profile="work", settings=PROFILE_KEY_SETTINGS
    )
    assert main(["work", "hi", "--dry-run", "--config", str(config)]) == 0
    text = capsys.readouterr().out
    assert main(["work", "hi", "--dry-run", "--json", "--config", str(config)]) == 0
    preview = capsys.readouterr().out
    assert "OPENROUTER_API_KEY" in json.loads(preview)["env_names"]
    assert "sk-or-test" not in text + preview


CLAUDE_AUTH_CHECK = """import json, os, sys
sys.stdin.buffer.read()
answer = json.dumps(os.environ.get("ANTHROPIC_AUTH_TOKEN") == os.environ["OR_WORK"])
document = {"type": "result", "subtype": "success", "is_error": False, "result": answer}
print(json.dumps({**document, "usage": {"input_tokens": 1, "output_tokens": 1}}))
"""


def test_openrouter_on_claude_takes_its_token_from_the_profile_env(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("OR_WORK", "sk-or-test")
    config = write_agent(
        tmp_path, "claude", CLAUDE_AUTH_CHECK, profile="work", settings=PROFILE_KEY_SETTINGS
    )
    assert main(["work", "hi", "--trace", "--json", "--config", str(config)]) == 0
    captured = capfd.readouterr()
    assert json.loads(captured.out)["output"] == "true"
    assert "sk-or-test" not in captured.out + captured.err


@pytest.mark.parametrize("value", ["", "${OR_EMPTY}"])
def test_openrouter_with_an_empty_profile_key_fails_before_launch(
    value: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("OR_EMPTY", "")
    config = write_agent(
        tmp_path,
        "codex",
        CODEX_SUCCESS,
        profile="work",
        settings=f'provider="openrouter"\nenv = {{ OPENROUTER_API_KEY = "{value}" }}\n',
    )
    assert main(["work", "hi", "--dry-run", "--config", str(config)]) == 2
    assert capsys.readouterr().err == (
        f"prat: {config}: profiles.work.provider 'openrouter': Codex needs OPENROUTER_API_KEY "
        "set to your OpenRouter key in prat's environment or the profile's env\n"
    )


@pytest.mark.usefixtures("installed_agents")
def test_openrouter_on_an_unsupported_agent_fails_on_use(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["gm", "--provider", "openrouter", "hi", "--dry-run"]) == 2
    assert capsys.readouterr().err == "prat: --provider: Gemini does not support a provider\n"
    config = tmp_path / "config.toml"
    config.write_text(
        'version=1\n[defaults]\nprovider="openrouter"\n[profiles.g]\nagent="gemini"\n',
        encoding="utf-8",
    )
    assert main(["pi", "hi", "--model", "m", "--dry-run", "--json", "--config", str(config)]) == 0
    assert json.loads(capsys.readouterr().out)["argv"][-2:] == ["--model", "openrouter/m"]
    assert main(["g", "hi", "--dry-run", "--config", str(config)]) == 2
    assert capsys.readouterr().err == (
        f"prat: {config}: defaults.provider (selector 'g'): Gemini does not support a provider\n"
    )


@pytest.mark.usefixtures("opencode_one_on_path")
@pytest.mark.parametrize(
    ("agent", "label"),
    [("oc", "OpenCode"), ("kilo", "Kilo"), ("pi", "Pi"), ("openclaw", "OpenClaw")],
)
def test_openrouter_without_a_model_fails_where_the_model_selects_the_provider(
    agent: str, label: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([agent, "--provider", "openrouter", "hi", "--dry-run"]) == 2
    assert capsys.readouterr().err == (
        f"prat: --provider: {label} needs a model with a provider; set --model or model\n"
    )


@pytest.mark.usefixtures("installed_agents")
def test_openrouter_keeps_an_already_prefixed_model(
    capsys: pytest.CaptureFixture[str],
) -> None:
    model = f"openrouter/{OPENROUTER_MODEL}"
    assert (
        main(["pi", "--provider", "openrouter", "--model", model, "hi", "--dry-run", "--json"]) == 0
    )
    argv = json.loads(capsys.readouterr().out)["argv"]
    assert argv[argv.index("--model") + 1] == model


@pytest.mark.parametrize(
    ("agent", "native", "message"),
    [
        ("goose", ["--provider", "x"], "Goose native argument '--provider'"),
        ("hermes", ["--provider=x"], "Hermes native argument '--provider=x'"),
        ("cx", ["-c", "model_provider=x"], "Codex native argument '-c model_provider=x'"),
        (
            "cx",
            ["-c", "model_providers.openrouter.base_url=x"],
            "Codex native argument '-c model_providers.openrouter.base_url=x'",
        ),
    ],
)
@pytest.mark.usefixtures("installed_agents")
def test_openrouter_reserves_the_native_provider_controls(
    agent: str,
    native: list[str],
    message: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    assert main([agent, "hi", "--dry-run", "--", *native]) == 0
    capsys.readouterr()
    assert main([agent, "--provider", "openrouter", "hi", "--dry-run", "--", *native]) == 2
    assert message in capsys.readouterr().err


def test_profile_env_for_a_variable_the_provider_sets_fails_on_use(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    config = write_agent(
        tmp_path,
        "claude",
        CLAUDE_SUCCESS,
        profile="routed",
        settings='provider="openrouter"\nenv = { ANTHROPIC_BASE_URL = "https://example.test" }\n',
    )
    assert main(["routed", "hi", "--dry-run", "--config", str(config)]) == 2
    assert capsys.readouterr().err == (
        f"prat: {config}: profiles.routed.env.ANTHROPIC_BASE_URL: prat sets ANTHROPIC_BASE_URL "
        "for Claude Code; remove it from env\n"
    )


@pytest.mark.parametrize("value", ["openroutr", "OpenRouter"])
def test_an_unknown_provider_suggests_the_known_one(
    value: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["cc", "--provider", value, "hi", "--dry-run"]) == 2
    assert capsys.readouterr().err == (
        f"prat: --provider {value!r}: expected one of openrouter; did you mean 'openrouter'?\n"
    )
    config = tmp_path / "config.toml"
    config.write_text(f'version=1\n[profiles.p]\nagent="claude"\nprovider="{value}"\n')
    assert main(["list", "--config", str(config)]) == 2
    assert capsys.readouterr().err.startswith(f"prat: {config}: profiles.p.provider {value!r}:")


def test_dispatch_runs_other_profiles_and_rejects_invalid_native_arguments_on_use(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    with config.open("a", encoding="utf-8") as stream:
        stream.write('\n[profiles.bad]\nagent="claude"\nnative_args=["--output-format", "text"]\n')
    assert main(["cx", "prompt", "--config", str(config), "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["argv"][2:4] == ["exec", "--json"]
    assert main(["bad", "prompt", "--config", str(config), "--dry-run", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "invalid_arguments"
    assert f"{config}: profiles.bad.native_args" in result["error"]["message"]


@pytest.mark.parametrize(
    ("code", "expected_exit", "expected_error"),
    [
        ("import sys;print('not json');sys.exit(7)", 7, "native_exit"),
        (
            'import json;print(json.dumps({"type":"turn.failed","error":{"message":"denied"}}))',
            1,
            "provider_error",
        ),
        ("import os;os.write(1,b'\\xff')", 1, "output_encoding"),
    ],
)
def test_runtime_failures_are_one_normalized_json_result(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    code: str,
    expected_exit: int,
    expected_error: str,
) -> None:
    config = write_agent(tmp_path, "codex", code)
    assert main(["cx", "prompt", "--config", str(config), "--json"]) == expected_exit
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["schema_version"] == 1
    assert result["status"] == "error"
    assert result["exit_code"] == expected_exit
    assert result["error"]["code"] == expected_error
    assert captured.out.count("\n") == 1


def test_invalid_utf8_stdout_from_a_whole_document_agent_is_an_encoding_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = (
        "import os, sys\nsys.stdin.buffer.read()\n"
        'os.write(1, b\'{"type":"result","subtype":"success","is_error":false,'
        '"result":"caf\\xe9"}\\n\')\n'
    )
    config = write_agent(tmp_path, "claude", code)
    assert main(["cc", "prompt", "--config", str(config), "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert (result["status"], result["exit_code"], result["error"]) == (
        "error",
        1,
        {"code": "output_encoding", "message": "agent stdout is not valid UTF-8"},
    )


@pytest.mark.parametrize(
    ("native", "expected"),
    [(2, 1), (3, 3), (124, 1), (125, 125), (126, 1), (127, 1), (130, 1), (255, 1)],
)
def test_reserved_native_exit_statuses_exit_one_and_keep_the_native_status(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], native: int, expected: int
) -> None:
    config = write_agent(tmp_path, "codex", f"import sys;sys.exit({native})")
    assert main(["cx", "prompt", "--config", str(config), "--json"]) == expected
    result = json.loads(capsys.readouterr().out)
    assert result["exit_code"] == expected
    assert result["native_exit_code"] == native
    assert result["error"] == {
        "code": "native_exit",
        "message": f"Codex exited with status {native}",
    }


TRACE = "Error: request failed\n    at fetch (a.js:1)\n    at run (b.js:2)\n    at main (c.js:3)\n"


def test_a_failed_agent_closing_line_names_the_status_after_its_own_stderr(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(
        tmp_path, "codex", f"import sys\nsys.stderr.write({TRACE!r})\nsys.exit(1)\n"
    )
    assert main(["cx", "prompt", "--config", str(config)]) == 1
    assert timeless(capfd.readouterr().err) == TRACE + "prat: Codex exited with status 1 after T\n"
    assert main(["cx", "prompt", "--config", str(config), "--json"]) == 1
    error = json.loads(capfd.readouterr().out)["error"]
    assert error == {
        "code": "native_exit",
        "message": "Codex exited with status 1\n" + TRACE.strip(),
    }


@pytest.mark.usefixtures("terminal_stderr")
def test_a_failed_run_on_a_terminal_ends_with_one_closing_line(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(
        tmp_path, "codex", f"import sys\nsys.stderr.write({TRACE!r})\nsys.exit(1)\n"
    )
    assert main(["cx", "prompt", "--config", str(config)]) == 1
    assert timeless(capfd.readouterr().err) == (
        f"prat: launching Codex\n{TRACE}{RED_LABEL} Codex exited with status 1 after T\n"
    )


@pytest.mark.parametrize(
    ("environ", "tty", "coloured"),
    [
        ({}, True, True),
        ({}, False, False),
        ({"NO_COLOR": "1"}, True, False),
        ({"NO_COLOR": ""}, True, True),
        ({"TERM": "dumb"}, True, False),
        ({"TERM": "xterm-256color"}, True, True),
        ({"CLICOLOR_FORCE": "1"}, False, True),
        ({"CLICOLOR_FORCE": "0"}, False, False),
        ({"CLICOLOR_FORCE": ""}, False, False),
        ({"CLICOLOR_FORCE": "1", "NO_COLOR": "1"}, False, False),
        ({"CLICOLOR_FORCE": "1", "TERM": "dumb"}, False, False),
    ],
)
def test_colour_follows_the_terminal_no_color_term_and_clicolor_force(
    environ: dict[str, str], tty: bool, coloured: bool
) -> None:
    assert colour_enabled(environ, tty=tty) is coloured


@pytest.mark.parametrize(
    ("environ", "label"),
    [({}, "prat:"), ({"CLICOLOR_FORCE": "1"}, RED_LABEL), ({"NO_COLOR": "1"}, "prat:")],
)
def test_a_refusal_on_a_pipe_is_coloured_only_when_forced(
    environ: dict[str, str],
    label: str,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    assert main(["nosuchagent", "x"]) == 2
    assert capfd.readouterr().err.startswith(f"{label} unknown selector 'nosuchagent'")


@pytest.mark.usefixtures("terminal_stderr")
def test_a_config_warning_on_a_terminal_has_a_yellow_label(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS, profile="work")
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text(config.read_text())
    local = tmp_path / ".pratfile"
    local.write_text('version=1\n[profiles.work]\nagent="cx"\n')
    assert main(["work", "prompt"]) == 0
    assert capfd.readouterr().err.startswith(
        f"\x1b[33mprat:\x1b[0m warning: {local}: profile 'work' replaces the profile from "
        f"{global_path}\nprat: launching Codex\n"
    )


def test_a_failed_agent_closing_line_appends_the_failure_it_reported_in_its_output(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "result": "Not logged in · Please run /login",
    }
    config = write_agent(
        tmp_path, "claude", f"import json, sys\nprint(json.dumps({result!r}))\nsys.exit(1)\n"
    )
    assert main(["cc", "prompt", "--config", str(config)]) == 1
    assert timeless(capfd.readouterr().err) == (
        "prat: Claude Code exited with status 1 after T; Not logged in · Please run /login\n"
    )
    assert main(["cc", "prompt", "--config", str(config), "--json"]) == 1
    assert json.loads(capfd.readouterr().out)["error"] == {
        "code": "native_exit",
        "message": "Claude Code exited with status 1\nNot logged in · Please run /login",
    }


def test_an_error_result_from_the_agent_is_the_error_message_and_not_the_answer(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "result": "Credit balance is too low",
    }
    config = write_agent(tmp_path, "claude", f"import json\nprint(json.dumps({result!r}))\n")
    assert main(["cc", "prompt", "--config", str(config)]) == 1
    captured = capfd.readouterr()
    assert (captured.out, timeless(captured.err)) == (
        "",
        "prat: Claude Code reported an error after T; Credit balance is too low\n",
    )
    assert main(["cc", "prompt", "--config", str(config), "--json"]) == 1
    payload = json.loads(capfd.readouterr().out)
    assert (payload["output"], payload["error"]) == (
        "",
        {"code": "provider_error", "message": "Credit balance is too low"},
    )


@pytest.mark.parametrize(
    ("agent", "selector", "message"),
    [
        (
            "claude",
            "cc",
            (
                "invalid Claude Code JSON: "
                "expecting property name enclosed in double quotes (line 1, column 2)"
            ),
        ),
        (
            "codex",
            "cx",
            (
                "invalid Codex JSONL on line 1: "
                "expecting property name enclosed in double quotes (column 2)"
            ),
        ),
    ],
)
def test_invalid_agent_json_names_the_decoder_reason_and_its_position(
    tmp_path: Path, capfd: pytest.CaptureFixture[str], agent: str, selector: str, message: str
) -> None:
    config = write_agent(tmp_path, agent, "print('{not json at all')\n")
    assert main([selector, "prompt", "--config", str(config)]) == 1
    assert timeless(capfd.readouterr().err).splitlines()[-1] == f"prat: {message} after T"
    assert main([selector, "prompt", "--config", str(config), "--json"]) == 1
    assert json.loads(capfd.readouterr().out)["error"] == {
        "code": "protocol_error",
        "message": message,
    }


@pytest.mark.parametrize(
    ("agent", "selector", "output", "message"),
    [
        (
            "claude",
            "cc",
            '{"a": "open',
            "invalid Claude Code JSON: unterminated string (line 1, column 7)",
        ),
        (
            "codex",
            "cx",
            '{"a": "tab\there"}\n',
            "invalid Codex JSONL on line 1: invalid control character (column 11)",
        ),
    ],
)
def test_a_json_reason_ending_in_at_reads_as_a_position(
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    agent: str,
    selector: str,
    output: str,
    message: str,
) -> None:
    config = write_agent(tmp_path, agent, f"import sys\nsys.stdout.write({output!r})\n")
    assert main([selector, "prompt", "--config", str(config), "--json"]) == 1
    assert json.loads(capfd.readouterr().out)["error"]["message"] == message


def test_an_agent_killed_by_a_signal_is_an_error_naming_the_signal(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(
        tmp_path, "codex", "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n"
    )
    assert main(["cx", "prompt", "--config", str(config)]) == 137
    assert timeless(capfd.readouterr().err) == "prat: Codex died from SIGKILL (signal 9) after T\n"
    assert main(["cx", "prompt", "--config", str(config), "--json"]) == 137
    result = json.loads(capfd.readouterr().out)
    assert (result["status"], result["exit_code"]) == ("error", 137)
    assert (result["native_exit_code"], result["native_signal"]) == (None, "SIGKILL")
    assert result["error"] == {
        "code": "native_signal",
        "message": "Codex died from SIGKILL (signal 9)",
    }


def test_an_interrupted_run_reports_the_signal_its_agent_died_from(tmp_path: Path) -> None:
    ready = tmp_path / "agent-ready"
    config = write_agent(
        tmp_path,
        "codex",
        f"import time\nfrom pathlib import Path\nPath({str(ready)!r}).touch()\ntime.sleep(30)\n",
    )
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
    }
    bootstrap = "import sys\nfrom pratfall.cli import main\nraise SystemExit(main(sys.argv[1:]))"
    process = subprocess.Popen(
        [sys.executable, "-c", bootstrap, "cx", "prompt", "--config", str(config), "--json"],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists(), "agent did not start"
        process.send_signal(signal.SIGTERM)
        stdout, stderr = process.communicate(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate()
    assert process.returncode == 143, stderr
    result = json.loads(stdout)
    assert (result["status"], result["exit_code"]) == ("interrupted", 143)
    assert (result["native_exit_code"], result["native_signal"]) == (None, "SIGTERM")
    assert result["error"]["code"] == "interrupted"


def test_notify_fires_after_a_successful_run_with_expected_osc9_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    with config.open("a", encoding="utf-8") as stream:
        stream.write("\n[defaults]\nnotify_after=0\n")
    isolate_notify_env(monkeypatch, tmp_path)
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    calls: list[bytes] = []
    monkeypatch.setattr("pratfall.notify.send", calls.append)
    assert main(["cx", "prompt", "--config", str(config), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "success"
    assert len(calls) == 1
    assert re.fullmatch(rb"\x1b\]9;prat: Codex done in " + DURATION.encode() + rb"\x07", calls[0])


def test_configured_notify_method_overrides_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    with config.open("a", encoding="utf-8") as stream:
        stream.write('\n[defaults]\nnotify_after=0\nnotify_method="osc777"\n')
    isolate_notify_env(monkeypatch, tmp_path)
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    calls: list[bytes] = []
    monkeypatch.setattr("pratfall.notify.send", calls.append)
    assert main(["cx", "prompt", "--config", str(config)]) == 0
    assert len(calls) == 1
    assert re.fullmatch(
        rb"\x1b\]777;notify;prat;Codex done in " + DURATION.encode() + rb"\x07", calls[0]
    )


def test_no_notify_flag_suppresses_notification_and_leaves_output_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    with config.open("a", encoding="utf-8") as stream:
        stream.write("\n[defaults]\nnotify_after=0\n")
    isolate_notify_env(monkeypatch, tmp_path)
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    calls: list[bytes] = []
    monkeypatch.setattr("pratfall.notify.send", calls.append)
    assert main(["cx", "prompt", "--config", str(config), "--json", "--no-notify"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "success"
    assert calls == []


def test_config_notify_false_suppresses_notification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    with config.open("a", encoding="utf-8") as stream:
        stream.write("\n[defaults]\nnotify=false\nnotify_after=0\n")
    isolate_notify_env(monkeypatch, tmp_path)
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    calls: list[bytes] = []
    monkeypatch.setattr("pratfall.notify.send", calls.append)
    assert main(["cx", "prompt", "--config", str(config), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "success"
    assert calls == []


def test_failing_native_exit_still_notifies_with_failed_wording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", "import sys;print('not json');sys.exit(7)")
    with config.open("a", encoding="utf-8") as stream:
        stream.write("\n[defaults]\nnotify_after=0\n")
    isolate_notify_env(monkeypatch, tmp_path)
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    calls: list[bytes] = []
    monkeypatch.setattr("pratfall.notify.send", calls.append)
    assert main(["cx", "prompt", "--config", str(config), "--json"]) == 7
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "error"
    assert len(calls) == 1
    assert re.fullmatch(
        rb"\x1b\]9;prat: Codex failed after " + DURATION.encode() + rb"\x07", calls[0]
    )


def test_dry_run_does_not_notify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    with config.open("a", encoding="utf-8") as stream:
        stream.write("\n[defaults]\nnotify_after=0\n")
    isolate_notify_env(monkeypatch, tmp_path)
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    calls: list[bytes] = []
    monkeypatch.setattr("pratfall.notify.send", calls.append)
    assert main(["cx", "prompt", "--config", str(config), "--dry-run", "--json"]) == 0
    capsys.readouterr()
    assert calls == []


def test_notify_skipped_when_stderr_is_not_a_tty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    with config.open("a", encoding="utf-8") as stream:
        stream.write("\n[defaults]\nnotify_after=0\n")
    isolate_notify_env(monkeypatch, tmp_path)
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False)
    calls: list[bytes] = []
    monkeypatch.setattr("pratfall.notify.send", calls.append)
    assert main(["cx", "prompt", "--config", str(config), "--json"]) == 0
    capsys.readouterr()
    assert calls == []


def test_default_threshold_suppresses_a_fast_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    isolate_notify_env(monkeypatch, tmp_path)
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    calls: list[bytes] = []
    monkeypatch.setattr("pratfall.notify.send", calls.append)
    assert main(["cx", "prompt", "--config", str(config), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["duration_ms"] < 10000
    assert calls == []


def test_send_raising_preserves_exit_code_and_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    with config.open("a", encoding="utf-8") as stream:
        stream.write("\n[defaults]\nnotify_after=0\n")
    isolate_notify_env(monkeypatch, tmp_path)
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)

    def boom(_payload: bytes) -> None:
        raise OSError("no tty")

    monkeypatch.setattr("pratfall.notify.send", boom)
    assert main(["cx", "prompt", "--config", str(config), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "success"


def test_progress_is_live_bounded_and_preserves_one_final_json_object(tmp_path: Path) -> None:
    ready = tmp_path / "progress-ready"
    release = tmp_path / "progress-release"
    fixture = f"""import json,time
print(json.dumps({{"type":"item.completed","item":{{"id":"a","type":"agent_message","text":"done"}}}}), flush=True)
open({str(ready)!r}, "w").write("ready")
while not __import__("os").path.exists({str(release)!r}): time.sleep(0.01)
print(json.dumps({{"type":"turn.completed","usage":{{"input_tokens":1,"cached_input_tokens":0,"output_tokens":1}}}}), flush=True)
"""
    config = write_agent(tmp_path, "codex", fixture)
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
    }
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "pratfall",
            "cx",
            "prompt",
            "--progress",
            "--json",
            "--config",
            str(config),
        ],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    stderr_data = bytearray()
    selected = selectors.DefaultSelector()
    try:
        assert process.stderr is not None
        selected.register(process.stderr, selectors.EVENT_READ)
        deadline = time.monotonic() + 5
        while b"answering" not in stderr_data and time.monotonic() < deadline:
            if selected.select(0.1):
                stderr_data.extend(os.read(process.stderr.fileno(), 4096))
        assert ready.exists()
        assert b"answering" in stderr_data
        assert process.poll() is None
        release.write_text("release", encoding="utf-8")
        stdout, remaining_stderr = process.communicate(timeout=5)
        result = json.loads(stdout)
        all_stderr = bytes(stderr_data) + remaining_stderr
        assert process.returncode == 0
        assert result["output"] == "done"
        assert stdout.count(b"\n") == 1
        assert b"launching Codex" in all_stderr
        assert b"starting" in all_stderr
        assert b"prat: Codex finished in " in all_stderr
        progress_lines = [line for line in all_stderr.splitlines() if b"s answering" in line]
        assert len(progress_lines) == 1
    finally:
        selected.close()
        if process.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def _progress_env(tmp_path: Path) -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
    }


def _fill_pipe(write_descriptor: int, padding: bytes = b"x") -> None:
    flags = fcntl.fcntl(write_descriptor, fcntl.F_GETFL)
    fcntl.fcntl(write_descriptor, fcntl.F_SETFL, flags | os.O_NONBLOCK)
    try:
        while True:
            os.write(write_descriptor, padding * 4096)
    except BlockingIOError:
        pass
    finally:
        fcntl.fcntl(write_descriptor, fcntl.F_SETFL, flags)


@pytest.mark.parametrize("collision", [False, True])
@pytest.mark.parametrize("trace", [False, True])
def test_progress_full_stderr_before_launch_does_not_block_or_change_flags(
    tmp_path: Path,
    collision: bool,
    trace: bool,
) -> None:
    marker = tmp_path / "full-before-launch"
    group_path = tmp_path / "full-before-launch.group"
    fixture = (
        f"import os;from pathlib import Path;Path({str(marker)!r}).touch();"
        f"Path({str(group_path)!r}).write_text(str(os.getpgrp()));" + CODEX_SUCCESS
    )
    config = write_agent(tmp_path, "codex", fixture, profile="work")
    if collision:
        global_path = tmp_path / "xdg/pratfall/config.toml"
        global_path.parent.mkdir(parents=True)
        global_path.write_text('version=1\n[profiles.work]\nagent="codex"\n')
    read_descriptor, write_descriptor = os.pipe()
    original_flags = fcntl.fcntl(write_descriptor, fcntl.F_GETFL)
    _fill_pipe(write_descriptor)
    process: subprocess.Popen[bytes] | None = None
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "pratfall",
                "cx",
                "prompt",
                "--progress",
                *(["--trace"] if trace else []),
                "--json",
                "--config",
                str(config),
            ],
            cwd=tmp_path,
            env=_progress_env(tmp_path),
            stdout=subprocess.PIPE,
            stderr=write_descriptor,
            start_new_session=True,
        )
        stdout = process.communicate(timeout=5)[0]
        result = json.loads(stdout)
        assert process.returncode == 0
        assert result["status"] == "success"
        assert json.loads(result["output"])["prompt"] == "prompt"
        assert stdout.count(b"\n") == 1
        assert marker.exists()
        assert time.monotonic() - started < 5
        restored_flags = fcntl.fcntl(write_descriptor, fcntl.F_GETFL)
        assert restored_flags & os.O_NONBLOCK == original_flags & os.O_NONBLOCK
    finally:
        if process is not None and process.poll() is None and group_path.exists():
            with suppress(ProcessLookupError):
                os.killpg(int(group_path.read_text()), signal.SIGKILL)
        if process is not None and process.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        os.close(write_descriptor)
        os.close(read_descriptor)


def test_progress_full_stderr_during_execution_does_not_stall_deadline_or_cleanup(
    tmp_path: Path,
) -> None:
    ready = tmp_path / "full-during-ready"
    release = tmp_path / "full-during-release"
    lock_path = tmp_path / "full-during.lock"
    group_path = tmp_path / "full-during.group"
    fixture = f"""import fcntl,json,os,time
lock = open({str(lock_path)!r}, "wb")
fcntl.flock(lock, fcntl.LOCK_EX)
open({str(group_path)!r}, "w").write(str(os.getpgrp()))
print(json.dumps({{"type":"item.completed","item":{{"id":"a","type":"agent_message","text":"partial"}}}}), flush=True)
open({str(ready)!r}, "w").write("ready")
while not os.path.exists({str(release)!r}): time.sleep(0.01)
time.sleep(30)
"""
    config = write_agent(tmp_path, "codex", fixture)
    read_descriptor, write_descriptor = os.pipe()
    original_flags = fcntl.fcntl(write_descriptor, fcntl.F_GETFL)
    process: subprocess.Popen[bytes] | None = None
    cleaned = False
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "pratfall",
                "cx",
                "prompt",
                "--progress",
                "--timeout",
                "1.2",
                "--json",
                "--config",
                str(config),
            ],
            cwd=tmp_path,
            env=_progress_env(tmp_path),
            stdout=subprocess.PIPE,
            stderr=write_descriptor,
            start_new_session=True,
        )
        deadline = time.monotonic() + 2
        while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        _fill_pipe(write_descriptor)
        release.touch()
        stdout = process.communicate(timeout=5)[0]
        result = json.loads(stdout)
        assert process.returncode == 124
        assert result["status"] == "timeout"
        assert result["output"] == "partial"
        assert stdout.count(b"\n") == 1
        assert time.monotonic() - started < 5
        cleaned = _lock_is_available(lock_path)
        assert cleaned
        restored_flags = fcntl.fcntl(write_descriptor, fcntl.F_GETFL)
        assert restored_flags & os.O_NONBLOCK == original_flags & os.O_NONBLOCK
    finally:
        if not cleaned and group_path.exists():
            with suppress(ProcessLookupError):
                os.killpg(int(group_path.read_text()), signal.SIGKILL)
        if process is not None and process.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        os.close(write_descriptor)
        os.close(read_descriptor)


@pytest.mark.parametrize(
    ("progress", "native_diagnostic"), [(False, True), (True, False), (True, True)]
)
@pytest.mark.parametrize("json_mode", [False, True])
def test_final_stderr_failure_preserves_output_and_cleans_owned_descendant(
    tmp_path: Path, native_diagnostic: bool, progress: bool, json_mode: bool
) -> None:
    ready = tmp_path / "final-failure-ready"
    release = tmp_path / "final-failure-release"
    lock_path = tmp_path / "final-failure.lock"
    pid_path = tmp_path / "final-failure.pid"
    group_path = tmp_path / "final-failure.group"
    descendant = (
        "import fcntl,os,sys,time;"
        "lock=open(sys.argv[2],'wb');fcntl.flock(lock,fcntl.LOCK_EX);"
        "open(sys.argv[3],'w').write(str(os.getpid()));"
        "os.close(1);os.close(2);os.write(int(sys.argv[1]),b'1');"
        "os.close(int(sys.argv[1]));time.sleep(30)"
    )
    diagnostic = "os.write(2,b'native diagnostic\\n')" if native_diagnostic else ""
    fixture = f"""import json,os,subprocess,sys,time
ready_read, ready_write = os.pipe()
subprocess.Popen([sys.executable, "-c", {descendant!r}, str(ready_write), {str(lock_path)!r}, {str(pid_path)!r}], pass_fds=(ready_write,))
os.close(ready_write)
os.read(ready_read, 1)
os.close(ready_read)
open({str(group_path)!r}, "w").write(str(os.getpgrp()))
open({str(ready)!r}, "w").write("ready")
while not os.path.exists({str(release)!r}): time.sleep(0.01)
print(json.dumps({{"type":"item.completed","item":{{"id":"a","type":"agent_message","text":"KEEP"}}}}), flush=True)
print(json.dumps({{"type":"turn.completed","usage":{{"input_tokens":1,"cached_input_tokens":0,"output_tokens":1}}}}), flush=True)
{diagnostic}
"""
    config = write_agent(tmp_path, "codex", fixture)
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "pratfall",
            "cx",
            "prompt",
            *(["--progress"] if progress else []),
            *(["--json"] if json_mode else []),
            "--config",
            str(config),
        ],
        cwd=tmp_path,
        env=_progress_env(tmp_path),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    stderr_data = bytearray()
    cleaned = False
    launched = b"s starting" if progress else b""
    try:
        assert process.stderr is not None
        selected = selectors.DefaultSelector()
        selected.register(process.stderr, selectors.EVENT_READ)
        deadline = time.monotonic() + 5
        while (
            (not ready.exists() or launched not in stderr_data)
            and process.poll() is None
            and time.monotonic() < deadline
        ):
            if selected.select(0.1):
                stderr_data.extend(os.read(process.stderr.fileno(), 4096))
        selected.close()
        assert ready.exists()
        assert launched in stderr_data
        process.stderr.close()
        process.stderr = None
        release.touch()
        stdout = process.communicate(timeout=6)[0]
        assert process.returncode == 1
        if json_mode:
            result = json.loads(stdout)
            assert result["status"] == "error"
            assert result["output"] == "KEEP"
            assert result["native_exit_code"] == 0
            assert result["error"]["code"] == "output_io_error"
            assert result["usage"]["input_tokens"] == 1
            assert result["usage"]["output_tokens"] == 1
        else:
            assert stdout == b"KEEP\n"
        assert stdout.count(b"\n") == 1
        cleaned = _lock_is_available(lock_path)
        assert cleaned
    finally:
        if not cleaned and group_path.exists():
            with suppress(ProcessLookupError):
                os.killpg(int(group_path.read_text()), signal.SIGKILL)
        if process.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()


@pytest.mark.parametrize("progress", [False, True])
def test_invalid_native_stderr_cleans_owned_descendant_after_parent_exit(
    tmp_path: Path, progress: bool
) -> None:
    ready = tmp_path / "encoding-failure-ready"
    lock_path = tmp_path / "encoding-failure.lock"
    group_path = tmp_path / "encoding-failure.group"
    descendant = (
        "import fcntl,os,sys,time;"
        "lock=open(sys.argv[2],'wb');fcntl.flock(lock,fcntl.LOCK_EX);"
        "os.close(1);os.close(2);os.write(int(sys.argv[1]),b'1');"
        "os.close(int(sys.argv[1]));time.sleep(30)"
    )
    fixture = f"""import json,os,subprocess,sys
ready_read, ready_write = os.pipe()
subprocess.Popen([sys.executable, "-c", {descendant!r}, str(ready_write), {str(lock_path)!r}], pass_fds=(ready_write,))
os.close(ready_write)
os.read(ready_read, 1)
os.close(ready_read)
open({str(group_path)!r}, "w").write(str(os.getpgrp()))
open({str(ready)!r}, "w").write("ready")
print(json.dumps({{"type":"item.completed","item":{{"id":"a","type":"agent_message","text":"KEEP"}}}}), flush=True)
print(json.dumps({{"type":"turn.completed","usage":{{"input_tokens":1,"cached_input_tokens":0,"output_tokens":1}}}}), flush=True)
os.write(2, b"\\xff")
"""
    config = write_agent(tmp_path, "codex", fixture)
    arguments = [
        sys.executable,
        "-m",
        "pratfall",
        "cx",
        "prompt",
        "--json",
        "--config",
        str(config),
    ]
    if progress:
        arguments.append("--progress")
    cleaned = False
    process = subprocess.Popen(
        arguments,
        cwd=tmp_path,
        env=_progress_env(tmp_path),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=6)
        result = json.loads(stdout)
        assert ready.read_text(encoding="utf-8") == "ready"
        assert process.returncode == 1
        assert result["status"] == "error"
        assert result["output"] == "KEEP"
        assert result["native_exit_code"] == 0
        assert result["error"] == {
            "code": "output_encoding",
            "message": "agent stderr is not valid UTF-8",
        }
        assert stdout.count(b"\n") == 1
        assert b"Traceback" not in stderr
        cleaned = _lock_is_available(lock_path)
        assert cleaned
    finally:
        if not cleaned and group_path.exists():
            with suppress(ProcessLookupError):
                os.killpg(int(group_path.read_text()), signal.SIGKILL)
        if process.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def _elapsed_progress(stderr: bytes | bytearray) -> list[tuple[float, str]]:
    pattern = re.compile(
        rb"prat: (?:([0-9]+)ms|([0-9]+\.[0-9])s) "
        rb"(starting|working|reasoning|using tools|answering|finishing)"
    )
    return [
        (
            int(match.group(1)) / 1000 if match.group(1) else float(match.group(2)),
            match.group(3).decode(),
        )
        for line in stderr.splitlines()
        if (match := pattern.fullmatch(line)) is not None
    ]


def test_progress_coalesces_mixed_burst_and_emits_idle_heartbeat(tmp_path: Path) -> None:
    ready = tmp_path / "heartbeat-ready"
    release = tmp_path / "heartbeat-release"
    group_path = tmp_path / "heartbeat.group"
    payload_marker = "PROMPT-TOOL-ANSWER-CONTENT"
    fixture = f"""import json,os,time
events = [
    {{"type":"thread.started","thread_id":"fixture"}},
    {{"type":"turn.started"}},
    {{"type":"item.started","item":{{"id":"reason","type":"reasoning"}}}},
    {{"type":"item.updated","item":{{"id":"tool","type":"command_execution"}}}},
    {{"type":"item.completed","item":{{"id":"answer","type":"agent_message","text":"done"}}}},
    {{"type":"future.event","payload":{payload_marker!r}}},
]
for event in events: print(json.dumps(event), flush=True)
open({str(group_path)!r}, "w").write(str(os.getpgrp()))
open({str(ready)!r}, "w").write("ready")
while not os.path.exists({str(release)!r}): time.sleep(0.01)
print(json.dumps({{"type":"turn.completed","usage":{{"input_tokens":0,"cached_input_tokens":0,"output_tokens":0}}}}), flush=True)
"""
    config = write_agent(tmp_path, "codex", fixture)
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "pratfall",
            "cx",
            "prompt",
            "--progress",
            "--timeout",
            "12",
            "--json",
            "--config",
            str(config),
        ],
        cwd=tmp_path,
        env=_progress_env(tmp_path),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    stderr_data = bytearray()
    started = time.monotonic()
    selected = selectors.DefaultSelector()
    try:
        assert process.stderr is not None
        selected.register(process.stderr, selectors.EVENT_READ)
        deadline = started + 8
        while len(_elapsed_progress(stderr_data)) < 3 and time.monotonic() < deadline:
            if selected.select(0.1):
                stderr_data.extend(os.read(process.stderr.fileno(), 4096))
        updates = _elapsed_progress(stderr_data)
        assert ready.exists()
        assert process.poll() is None
        assert [category for _elapsed, category in updates[:3]] == [
            "starting",
            "answering",
            "working",
        ]
        assert 4.5 <= updates[2][0] - updates[1][0] <= 6.5
        release.touch()
        stdout, remaining_stderr = process.communicate(timeout=5)
        all_stderr = bytes(stderr_data) + remaining_stderr
        result = json.loads(stdout)
        final_updates = _elapsed_progress(all_stderr)
        assert process.returncode == 0
        assert result["status"] == "success"
        assert result["output"] == "done"
        assert payload_marker.encode() not in all_stderr
        assert stdout.count(b"\n") == 1
        assert all(current[0] - previous[0] >= 0.9 for previous, current in pairwise(final_updates))
    finally:
        selected.close()
        if process.poll() is None:
            release.touch()
            if group_path.exists():
                with suppress(ProcessLookupError):
                    os.killpg(int(group_path.read_text()), signal.SIGKILL)
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()


@pytest.mark.parametrize(("failure_at", "json_mode"), [("error", False), ("flush", True)])
def test_final_diagnostic_and_flush_failures_preserve_results(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure_at: str,
    json_mode: bool,
) -> None:
    class FailingDiagnostics(io.StringIO):
        flushes = 0

        def write(self, value: str) -> int:
            if failure_at == "error" and value.startswith("prat: Codex reported an error"):
                raise OSError("diagnostic write failed")
            return super().write(value)

        def flush(self) -> None:
            self.flushes += 1
            if failure_at == "flush" and self.flushes == 2:
                raise OSError("diagnostic flush failed")
            super().flush()

    config = write_agent(tmp_path, "codex", "")
    process = ProcessResult(
        ConsumedCapture(
            DecodedOutput(
                output="KEEP",
                usage=Usage(input_tokens=3, output_tokens=2),
                reported_models=("native-model",),
                cost_usd=0.01,
                error=ResultError("provider_error", "native failed"),
            )
        ),
        b"",
        0,
        12,
        process_group=123,
    )
    cleaned: list[int] = []
    monkeypatch.setattr(dispatch_module, "run", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(dispatch_module, "cleanup_process_group", cleaned.append)
    monkeypatch.setattr(sys, "stderr", FailingDiagnostics())
    arguments = ["cx", "prompt", "--config", str(config)]
    if json_mode:
        arguments.append("--json")
    assert main(arguments) == 1
    output = capsys.readouterr().out
    if json_mode:
        result = json.loads(output)
        assert result["error"]["code"] == "output_io_error"
        assert result["output"] == "KEEP"
        assert result["native_exit_code"] == 0
        assert result["usage"]["input_tokens"] == 3
        assert result["usage"]["output_tokens"] == 2
        assert result["reported_models"] == ["native-model"]
        assert result["cost_usd"] == 0.01
    else:
        assert output == "KEEP\n"
    assert cleaned == [123]


def test_final_presentation_cleanup_failure_stays_normalized() -> None:
    process = ProcessResult(RawCapture(), b"", 0, 12, process_group=123)
    updated = dispatch_module._with_failure(
        process,
        _presentation_error(BrokenPipeError("closed diagnostics")),
        "permission denied",
    )
    assert updated.error == ResultError(
        "output_io_error",
        "cannot write diagnostics to stderr: closed diagnostics; "
        "process-group cleanup failed: permission denied",
    )
    assert updated.native_exit_code == 0


def test_unverified_bounded_cleanup_preserves_primary_failure_and_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signals: list[signal.Signals] = []
    monkeypatch.setattr(runner_module, "_process_group_exists", lambda _group: True)
    monkeypatch.setattr(
        runner_module, "_signal_group", lambda _group, chosen: signals.append(chosen)
    )
    no_grace = RunLimits(terminate_grace=0, final_drain_grace=0)
    cleanup_error = runner_module.cleanup_process_group(123, no_grace)
    assert signals == [signal.SIGTERM, signal.SIGKILL]
    assert cleanup_error == "could not verify owned process-group cleanup before the deadline"

    monkeypatch.setattr(dispatch_module, "cleanup_process_group", lambda _group: cleanup_error)
    primary = ResultError("stdout_limit_exceeded", "primary output failure")
    process = ProcessResult(
        ConsumedCapture(DecodedOutput(output="KEEP", error=primary)),
        b"",
        17,
        12,
        error=primary,
        process_group=123,
    )
    updated = dispatch_module._after_run_presentation_failure(
        process, BrokenPipeError("closed diagnostics")
    )
    assert updated.error == ResultError(
        "stdout_limit_exceeded",
        "primary output failure; process-group cleanup failed: could not verify "
        "owned process-group cleanup before the deadline",
    )
    assert updated.native_exit_code == 17
    assert updated.capture == ConsumedCapture(DecodedOutput(output="KEEP", error=primary))


def test_quiet_run_has_no_elapsed_progress_events(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    assert main(["cx", "prompt", "--config", str(config), "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["status"] == "success"
    assert captured.err == "native diagnostic\n"


def test_closed_stderr_with_progress_preserves_normalized_json_and_does_not_launch(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "launched"
    config = write_agent(
        tmp_path,
        "codex",
        f"from pathlib import Path;Path({str(marker)!r}).touch()",
    )
    bootstrap = """
import os,sys
os.close(2)
from pratfall.cli import main
raise SystemExit(main(sys.argv[1:]))
"""
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
    }
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            bootstrap,
            "cx",
            "prompt",
            "--progress",
            "--json",
            "--config",
            str(config),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        timeout=5,
        check=False,
    )
    result = json.loads(completed.stdout)
    assert completed.returncode == 1
    assert result["error"]["code"] == "output_io_error"
    assert result["output"] == ""
    assert not marker.exists()


def test_progress_lines_format_elapsed_time_like_the_closing_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def run_with_progress(
        *_args: object, progress: Callable[[int, Activity], None], **_kwargs: object
    ) -> ProcessResult:
        progress(65_600, "working")
        return ProcessResult(ConsumedCapture(DecodedOutput(output="KEEP")), b"", 0, 65_600)

    config = write_agent(tmp_path, "codex", "")
    monkeypatch.setattr(dispatch_module, "run", run_with_progress)
    diagnostics = tmp_path / "diagnostics.log"
    with diagnostics.open("w", encoding="utf-8") as stream:
        monkeypatch.setattr(sys, "stderr", stream)
        assert main(["cx", "prompt", "--progress", "--config", str(config)]) == 0
    assert capsys.readouterr().out == "KEEP\n"
    assert diagnostics.read_text(encoding="utf-8") == (
        "prat: launching Codex\nprat: 1m 6s working\nprat: Codex finished in 1m 6s\n"
    )


def test_progress_restores_stderr_flags_and_replays_native_diagnostics_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    diagnostics = tmp_path / "diagnostics.log"
    with diagnostics.open("w", encoding="utf-8") as stream:
        original_flags = fcntl.fcntl(stream.fileno(), fcntl.F_GETFL)
        monkeypatch.setattr(sys, "stderr", stream)
        assert main(["cx", "prompt", "--progress", "--json", "--config", str(config)]) == 0
        restored_flags = fcntl.fcntl(stream.fileno(), fcntl.F_GETFL)
    result = json.loads(capsys.readouterr().out)
    written = diagnostics.read_text(encoding="utf-8")
    assert result["status"] == "success"
    assert restored_flags & os.O_NONBLOCK == original_flags & os.O_NONBLOCK
    assert written.count("native diagnostic") == 1
    assert "s starting" in written
    assert re.search(rf"prat: Codex finished in {DURATION}\n", written)


def test_progress_relays_all_post_run_stderr_to_a_terminal_that_keeps_reading(
    tmp_path: Path,
) -> None:
    noise = "import sys\nfor index in range(4000): print(f'line {index} ' + 'x' * 70, file=sys.stderr)\n"
    config = write_agent(tmp_path, "claude", noise + CLAUDE_SUCCESS)
    primary, secondary = os.openpty()
    try:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "pratfall",
                "cc",
                "hello",
                "--progress",
                "--config",
                str(config),
            ],
            cwd=tmp_path,
            env=_progress_env(tmp_path),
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
    assert [line for line in lines if line.startswith("line ")] == [
        f"line {index} " + "x" * 70 for index in range(4000)
    ]
    assert lines[-3] == "claude diagnostic"
    assert re.fullmatch(rf"prat: Claude Code finished in {DURATION}", lines[-2])
    assert lines[-1] == ""


def test_progress_ends_with_one_note_on_a_new_line_when_post_run_stderr_is_cut(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def cut_native_stderr(descriptor: int, data: bytes, deadline: float | None = None) -> int:
        return os.write(descriptor, data[:8] if b"native diagnostic" in data else data)

    monkeypatch.setattr(presentation_module, "write_nonblocking", cut_native_stderr)
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    diagnostics = tmp_path / "diagnostics.log"
    with diagnostics.open("w", encoding="utf-8") as stream:
        monkeypatch.setattr(sys, "stderr", stream)
        assert main(["cx", "prompt", "--progress", "--json", "--config", str(config)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "success"
    assert diagnostics.read_text(encoding="utf-8").endswith(
        "\nnative d\nprat: stderr output truncated; the reader did not keep up\n"
    )


@pytest.mark.usefixtures("terminal_stderr")
def test_native_stderr_write_failure_preserves_results_and_cleans_up_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FailingNativeReplay(io.StringIO):
        def write(self, value: str) -> int:
            if value == "native noise\n":
                raise OSError("native replay failed")
            return super().write(value)

    config = write_agent(tmp_path, "codex", "")
    process = ProcessResult(
        ConsumedCapture(
            DecodedOutput(
                output="KEEP",
                usage=Usage(input_tokens=3, output_tokens=2),
                reported_models=("native-model",),
                cost_usd=0.01,
            )
        ),
        b"native noise\n",
        0,
        12,
        process_group=123,
    )
    cleaned: list[int] = []
    stream = FailingNativeReplay()
    monkeypatch.setattr(dispatch_module, "run", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(dispatch_module, "cleanup_process_group", cleaned.append)
    monkeypatch.setattr(sys, "stderr", stream)
    assert main(["cx", "prompt", "--config", str(config), "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["error"] == {
        "code": "output_io_error",
        "message": "cannot write diagnostics to stderr: native replay failed",
    }
    assert result["output"] == "KEEP"
    assert result["usage"]["input_tokens"] == 3
    assert result["reported_models"] == ["native-model"]
    assert result["cost_usd"] == 0.01
    assert cleaned == [123]
    assert stream.getvalue() == "prat: launching Codex\n"


def test_progress_stderr_failure_restores_flags_without_redirecting_the_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = tmp_path / "launched"
    config = write_agent(
        tmp_path,
        "codex",
        f"from pathlib import Path;Path({str(marker)!r}).touch()",
    )
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    stream = os.fdopen(write_fd, "w", encoding="utf-8")
    original = fcntl.fcntl(write_fd, fcntl.F_GETFL)
    monkeypatch.setattr(sys, "stderr", stream)
    exit_code = main(["cx", "prompt", "--progress", "--json", "--config", str(config)])
    restored = fcntl.fcntl(write_fd, fcntl.F_GETFL)
    mode = os.fstat(write_fd).st_mode
    with suppress(OSError):
        stream.close()
    assert exit_code == 1
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "output_io_error"
    assert not marker.exists()
    assert original & os.O_NONBLOCK == 0
    assert restored & os.O_NONBLOCK == 0
    assert stat.S_ISFIFO(mode)


def test_progress_run_never_changes_stderr_flags_including_config_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_config = write_agent(tmp_path, "codex", CODEX_SUCCESS, profile="work")
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text(fake_config.read_text(), encoding="utf-8")
    local_path = tmp_path / ".pratfile"
    local_path.write_text('version=1\n[profiles.work]\nagent="cx"\n', encoding="utf-8")
    diagnostics = tmp_path / "diagnostics.log"
    with diagnostics.open("w", encoding="utf-8") as stream:
        descriptor = stream.fileno()
        original = fcntl.fcntl(descriptor, fcntl.F_GETFL)
        real_fcntl = fcntl.fcntl
        applied: list[int] = []

        def recording(fd: int, operation: int, *rest: int) -> int:
            if operation == fcntl.F_SETFL and fd == descriptor:
                applied.append(rest[0])
            return real_fcntl(fd, operation, *rest)

        monkeypatch.setattr(fcntl, "fcntl", recording)
        monkeypatch.setattr(sys, "stderr", stream)
        exit_code = main(["work", "prompt", "--progress", "--json"])
        restored = fcntl.fcntl(descriptor, fcntl.F_GETFL)
    assert exit_code == 0
    assert json.loads(capsys.readouterr().out)["status"] == "success"
    written = diagnostics.read_text(encoding="utf-8")
    assert f"prat: warning: {local_path}: profile 'work' replaces" in written
    assert re.search(rf"prat: Codex finished in {DURATION}\n", written)
    assert applied == []
    assert restored & os.O_NONBLOCK == original & os.O_NONBLOCK


def test_missing_and_nonexecutable_agents_map_to_shell_exit_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = write_agent(
        tmp_path,
        "codex",
        "",
        command=[str(tmp_path / "missing")],
    )
    assert main(["cx", "prompt", "--config", str(missing), "--json"]) == 127
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "executable_not_found"
    blocked_file = tmp_path / "blocked"
    blocked_file.write_text("plain", encoding="utf-8")
    blocked = write_agent(tmp_path, "claude", "", command=[str(blocked_file)])
    assert main(["cc", "prompt", "--config", str(blocked), "--json"]) == 126
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "executable_not_executable"


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["cx"], "exactly one prompt"),
        (["cx", "one", "two"], "cx takes one prompt but got 2 words; quote it: prat cx 'one two'"),
        (["cx", "--prompt", "-x"], "write --prompt=-x if it is"),
        (["cx", "--prompt", "hi", "there"], "exactly one prompt"),
        (["cx", ""], "prompt is empty or whitespace-only"),
        (["cx", "a\0b"], "NUL"),
        (["--timeout=nan", "cx", "prompt"], "expected a positive number, 0 or none"),
        (["--max-turns=1.5", "cc", "prompt"], "positive integer"),
        (["--max-turns=4294967296", "cc", "prompt"], "positive integer"),
        (["cx", "prompt", "--cwd=/missing-prat-directory"], "does not exist"),
    ],
)
def test_run_argument_errors_use_full_json_contract_when_requested(
    arguments: list[str], message: str, capsys: pytest.CaptureFixture[str], no_process_spawn: None
) -> None:
    assert main(["--json", *arguments]) == 2
    result = json.loads(capsys.readouterr().out)
    assert set(result) == {
        "schema_version",
        "agent",
        "profile",
        "model",
        "reported_models",
        "cost_usd",
        "status",
        "output",
        "structured_output",
        "exit_code",
        "native_exit_code",
        "native_signal",
        "native_session_id",
        "duration_ms",
        "usage",
        "error",
    }
    assert result["status"] == "error"
    assert result["error"]["code"] == "invalid_arguments"
    assert message in result["error"]["message"]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["--timeout", "5abc"], "--timeout '5abc': expected a positive number, 0 or none"),
        (["--timeout=-1"], "--timeout '-1': expected a positive number, 0 or none"),
        (["--timeout=inf"], "--timeout 'inf': expected a positive number, 0 or none"),
        (["--timeout=off"], "--timeout 'off': expected a positive number, 0 or none"),
        (["--max-budget-usd", "inf"], "--max-budget-usd 'inf': expected a finite positive number"),
        (["--max-budget-usd", "0"], "--max-budget-usd '0': expected a finite positive number"),
        (
            ["--max-budget-usd", "five"],
            "--max-budget-usd 'five': expected a finite positive number",
        ),
        (["--max-turns", "0"], "--max-turns '0': expected a positive integer"),
        (["--max-turns", "1.5"], "--max-turns '1.5': expected a positive integer"),
    ],
)
def test_number_errors_name_the_rejected_value(
    arguments: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["cc", "prompt", *arguments, "--dry-run"]) == 2
    assert capsys.readouterr().err == f"prat: {message}\n"


@pytest.mark.parametrize(
    ("flag", "value", "message"),
    [
        ("--timeout", "-1", "--timeout '-1': expected a positive number, 0 or none"),
        ("--max-turns", "-2", "--max-turns '-2': expected a positive integer"),
        ("--max-budget-usd", "-3", "--max-budget-usd '-3': expected a finite positive number"),
    ],
)
def test_a_separate_negative_number_goes_straight_to_the_range_error(
    flag: str, value: str, message: str, capsys: pytest.CaptureFixture[str], no_process_spawn: None
) -> None:
    assert main(["cc", flag, value, "prompt", "--dry-run"]) == 2
    assert capsys.readouterr().err == f"prat: {message}\n"


def test_a_second_double_dash_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "claude", CLAUDE_SUCCESS)
    arguments = ["cc", "hi", "--config", str(config), "--dry-run", "--", "--x", "--", "--y"]
    assert main(arguments) == 2
    assert capsys.readouterr().err == "prat: arguments after --: a second -- is not accepted\n"


def test_a_configured_double_dash_is_refused_without_calling_it_second(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(
        tmp_path, "claude", CLAUDE_SUCCESS, profile="review", settings='native_args = ["--"]\n'
    )
    arguments = ["review", "hi", "--config", str(config), "--dry-run", "--", "--x"]
    assert main(arguments) == 2
    assert capsys.readouterr().err == (
        f"prat: {config}: profiles.review.native_args: '--' is not accepted\n"
    )


@pytest.mark.usefixtures("installed_agents")
def test_json_token_consumed_as_an_option_value_is_not_an_output_flag(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["cx", "prompt", "--model=--json", "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("command: ")


@pytest.mark.parametrize(
    "flag",
    [
        "--model",
        "--session-id",
        "--instructions",
        "--timeout",
        "-t",
        "-f",
    ],
)
def test_separate_value_starting_with_a_dash_is_refused_before_launch(
    flag: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    launched = tmp_path / "launched"
    config = write_agent(tmp_path, "claude", f"open({str(launched)!r}, 'w').close()")
    assert main(["cc", flag, "--dry-run", "hi", "--config", str(config)]) == 2
    assert capsys.readouterr().err == (
        f"prat: {flag} requires a value; '--dry-run' is not a value; "
        f"write {flag}=--dry-run if it is\n"
    )
    assert not launched.exists()


@pytest.mark.usefixtures("installed_agents")
def test_equals_value_may_start_with_a_dash(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["cc", "--model=--dry-run", "--dry-run", "--json", "hi"]) == 0
    assert json.loads(capsys.readouterr().out)["model"] == "--dry-run"


def test_separate_value_refusal_is_reported_as_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["cc", "--model", "-x", "--json", "--dry-run", "hi"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == {
        "code": "invalid_arguments",
        "message": "--model requires a value; '-x' is not a value; write --model=-x if it is",
    }


def test_value_flag_at_the_end_of_the_line_requires_a_value(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["cc", "--dry-run", "hi", "--model"]) == 2
    assert capsys.readouterr().err == "prat: --model requires a value\n"


CLAUDE_STDIN_SIZE = """import json, sys
size = len(sys.stdin.buffer.read())
document = {"type": "result", "subtype": "success", "is_error": False, "result": str(size)}
print(json.dumps({**document, "usage": {"input_tokens": 1, "output_tokens": 1}}))
"""


def test_a_prompt_over_max_prompt_fails_and_a_larger_setting_sends_every_byte(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "big.txt").write_bytes(b"x" * 5_000_000)
    config = write_agent(tmp_path, "claude", CLAUDE_STDIN_SIZE)
    assert main(["cc", "-f", "big.txt", "--config", str(config)]) == 2
    assert capsys.readouterr().err == (
        "prat: prompt is 5000000 bytes; the limit is 4 MiB (built-in default); "
        "raise max_prompt to send more\n"
    )
    config.write_text(config.read_text() + '\n[defaults]\nmax_prompt = "16m"\n')
    assert main(["cc", "-f", "big.txt", "--config", str(config)]) == 0
    assert capsys.readouterr().out == "5000000\n"


def test_a_smaller_max_prompt_applies_to_an_argument_agent_and_stops_stdin(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.toml"
    config.write_text('version=1\n[defaults]\nmax_prompt = "64k"\n', encoding="utf-8")
    (tmp_path / "100k.txt").write_bytes(b"x" * 100_000)
    assert main(["gm", "-f", "100k.txt", "--dry-run", "--config", str(config)]) == 2
    assert capsys.readouterr().err == (
        "prat: prompt is 100000 bytes; the limit is 64 KiB (defaults (local)); "
        "raise max_prompt to send more\n"
    )
    stream = io.BytesIO(b"y" * (1024 * 1024))
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(stream))
    assert main(["cc", "--dry-run", "--config", str(config)]) == 2
    assert capsys.readouterr().err == (
        "prat: prompt is more than 65536 bytes; the limit is 64 KiB (defaults (local)); "
        "raise max_prompt to send more\n"
    )
    assert stream.tell() <= 65536 + 65536


def test_a_prompt_over_a_profile_max_prompt_names_the_profile(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(
        tmp_path, "claude", CLAUDE_STDIN_SIZE, profile="tiny", settings="max_prompt=16\n"
    )
    assert main(["tiny", "x" * 44, "--config", str(config)]) == 2
    assert capsys.readouterr().err == (
        "prat: prompt is 44 bytes; the limit is 16 bytes (profiles.tiny (local)); "
        "raise max_prompt to send more\n"
    )


@pytest.mark.parametrize(
    ("selector", "line", "size"),
    [
        ("cc", "max_prompt: 4 MiB (built-in default)", 4194304),
        ("big", "max_prompt: 16 MiB (profiles.big (local))", 16777216),
        ("small-gm", "max_prompt: 64 KiB (defaults (local))", 65536),
        ("gm", f"max_prompt: {argument_limit_text('Gemini')}", argument_limit("Gemini")),
    ],
)
@pytest.mark.usefixtures("installed_agents")
def test_dry_run_shows_max_prompt_and_where_it_was_set(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], selector: str, line: str, size: int
) -> None:
    config = tmp_path / "config.toml"
    defaults = '[defaults]\nmax_prompt = "64k"\n' if selector == "small-gm" else ""
    config.write_text(
        f'version=1\n{defaults}[profiles.big]\nagent="claude"\nmax_prompt="16m"\n'
        '[profiles.small-gm]\nagent="gemini"\n',
        encoding="utf-8",
    )
    assert main([selector, "hi", "--dry-run", "--config", str(config)]) == 0
    assert line in capsys.readouterr().out.splitlines()
    assert main([selector, "hi", "--dry-run", "--json", "--config", str(config)]) == 0
    assert json.loads(capsys.readouterr().out)["max_prompt"] == size


@pytest.mark.parametrize(
    ("agent", "selector", "message"),
    [
        ("codex", "cx", None),
        ("claude", "cc", None),
        (
            "gemini",
            "gm",
            f"prompt is 1100001 bytes; the limit is {argument_limit_text('Gemini')}",
        ),
        (
            "kiro",
            "kiro",
            f"prompt is 1100001 bytes; the limit is {argument_limit_text('Kiro')}",
        ),
    ],
)
def test_prompt_limit_follows_how_the_agent_takes_its_prompt(
    agent: str,
    selector: str,
    message: str | None,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_agent(tmp_path, agent, "raise SystemExit('must not launch')")
    big = tmp_path / "big"
    big.write_bytes(b"x" * 1100001)
    arguments = [selector, "-f", str(big), "--config", str(config), "--dry-run", "--json"]
    if message is None:
        assert main(arguments) == 0
        assert json.loads(capsys.readouterr().out)["stdin_bytes"] == 1100001
        return
    assert main(arguments) == 2
    assert json.loads(capsys.readouterr().out)["error"] == {
        "code": "invalid_arguments",
        "message": message,
    }


@pytest.mark.parametrize("excess", [0, 1])
def test_argument_agent_limit_covers_contexts(
    excess: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "gemini", "raise SystemExit('must not launch')")
    header = b'# Context: "notes.md"\n\n'
    (tmp_path / "notes.md").write_bytes(
        b"x" * (argument_limit("Gemini") - len(header) - 2 - len(b"task") + excess)
    )
    arguments = ["gm", "task", "--context", "notes.md", "--config", str(config), "--dry-run"]
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        code = main([*arguments, "--json"])
    result = json.loads(capsys.readouterr().out)
    if excess:
        assert code == 2
        assert result["error"]["message"] == (
            f"prompt is {argument_limit('Gemini') + 1} bytes; "
            f"the limit is {argument_limit_text('Gemini')}"
        )
    else:
        assert code == 0
        assert len(result["argv"][-1].removeprefix("--prompt=")) == argument_limit("Gemini")


@pytest.mark.parametrize(
    ("agent", "label", "limit"),
    [("gemini", "Gemini", 131062), ("kiro", "Kiro", 131071)],
)
def test_linux_argument_limit_leaves_room_for_the_prompt_flag(
    agent: str,
    label: str,
    limit: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    config = write_agent(tmp_path, agent, "raise SystemExit('must not launch')")
    text = (
        f"{limit} bytes ({label} takes the prompt as an argument; "
        "Linux limits one argument to 128 KiB)"
    )
    prompt = tmp_path / "prompt"
    prompt.write_bytes(b"x" * limit)
    run = [agent, "-f", str(prompt), "--config", str(config), "--dry-run"]
    assert main(run) == 0
    assert f"max_prompt: {text}" in capsys.readouterr().out.splitlines()
    assert main([*run, "--json"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert (preview["max_prompt"], len(preview["argv"][-1])) == (limit, 131071)
    prompt.write_bytes(b"x" * (limit + 1))
    assert main([*run, "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["message"] == (
        f"prompt is {limit + 1} bytes; the limit is {text}"
    )
    assert main(["help", agent, "--config", str(config)]) == 0
    assert capsys.readouterr().out.splitlines()[0].endswith(f"argument_prompt_limit={limit} bytes")
    assert main(["list", "agents", "--json", "--config", str(config)]) == 0
    records = json.loads(capsys.readouterr().out)["agents"]
    assert [r["capabilities"]["argument_prompt_limit"] for r in records if r["name"] == agent] == [
        limit
    ]


@pytest.mark.usefixtures("installed_agents")
def test_prompt_byte_limit_and_invalid_stdin_utf8(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    exact = "é" * (DEFAULT_MAX_PROMPT // 2)
    assert main(["cx", exact, "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["stdin_bytes"] == DEFAULT_MAX_PROMPT
    assert main(["cx", exact + "é", "--dry-run", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_arguments"
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"\xff")))
    assert main(["cx", "-", "--dry-run", "--json"]) == 2
    assert "not valid UTF-8" in json.loads(capsys.readouterr().out)["error"]["message"]


def test_broken_output_pipe_returns_one_after_child_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "finished"
    code = f"from pathlib import Path;Path({str(marker)!r}).write_text('done');" + CODEX_SUCCESS
    config = write_agent(tmp_path, "codex", code)
    monkeypatch.setattr(sys, "stdout", BrokenOutput())
    assert main(["cx", "prompt", "--config", str(config)]) == 1
    assert marker.read_text(encoding="utf-8") == "done"


def _run_with_closed_stdout(
    tmp_path: Path, arguments: list[str]
) -> subprocess.CompletedProcess[bytes]:
    consumer = tmp_path / "consumer"
    consumer.mkdir(exist_ok=True)
    read_descriptor, write_descriptor = os.pipe()
    os.close(read_descriptor)
    env = {
        "HOME": str(tmp_path / "home"),
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
    }
    try:
        process = subprocess.Popen(
            [sys.executable, "-m", "pratfall", *arguments],
            cwd=consumer,
            env=env,
            stdout=write_descriptor,
            stderr=subprocess.PIPE,
        )
    finally:
        os.close(write_descriptor)
    stderr = process.communicate(timeout=10)[1]
    return subprocess.CompletedProcess(process.args, process.returncode, b"", stderr)


def test_management_output_to_early_closed_pipe_returns_one(tmp_path: Path) -> None:
    completed = _run_with_closed_stdout(tmp_path, ["list", "agents"])
    assert completed.returncode == 1
    assert b"BrokenPipeError" not in completed.stderr


@pytest.mark.parametrize("argument", ["--help", "--version"])
def test_argparse_output_to_early_closed_pipe_returns_one(tmp_path: Path, argument: str) -> None:
    completed = _run_with_closed_stdout(tmp_path, [argument])
    assert completed.returncode == 1
    assert b"BrokenPipeError" not in completed.stderr


@pytest.mark.parametrize("json_mode", [False, True])
def test_successful_fake_agent_output_to_early_closed_pipe_returns_one(
    tmp_path: Path, json_mode: bool
) -> None:
    fake = tmp_path / "fake.py"
    fake.write_text(CLAUDE_SUCCESS, encoding="utf-8")
    config = tmp_path / "config.toml"
    config.write_text(
        f"version=1\n[agents.claude]\ncommand={json.dumps([sys.executable, str(fake)])}\n",
        encoding="utf-8",
    )
    arguments = ["cc", "prompt", "--config", str(config)]
    if json_mode:
        arguments.append("--json")
    completed = _run_with_closed_stdout(tmp_path, arguments)
    assert completed.returncode == 1
    assert b"BrokenPipeError" not in completed.stderr
    assert completed.stderr == b"claude diagnostic\n"


GEMINI_SURROGATE_ERROR = r"""import sys
sys.stdout.write('{"error":{"type":"x","message":"bad\\ud800"}}')
"""


def test_surrogate_provider_message_emits_one_normalized_json_result(tmp_path: Path) -> None:
    config = write_agent(tmp_path, "gemini", GEMINI_SURROGATE_ERROR)
    completed = subprocess.run(
        [sys.executable, "-m", "pratfall", "gm", "prompt", "--json", "--config", str(config)],
        cwd=tmp_path,
        env=_progress_env(tmp_path),
        capture_output=True,
        timeout=20,
        check=False,
    )
    result = json.loads(completed.stdout)
    assert completed.returncode == 1
    assert completed.stdout.count(b"\n") == 1
    assert result["status"] == "error"
    assert result["agent"] == "gemini"
    assert result["error"]["code"] == "internal_error"
    assert "UnicodeEncodeError" in result["error"]["message"]
    assert b"Traceback" not in completed.stderr


def test_surrogate_provider_message_in_text_mode_keeps_the_native_diagnostic(
    tmp_path: Path,
) -> None:
    config = write_agent(tmp_path, "gemini", GEMINI_SURROGATE_ERROR)
    completed = subprocess.run(
        [sys.executable, "-m", "pratfall", "gm", "prompt", "--config", str(config)],
        cwd=tmp_path,
        env=_progress_env(tmp_path),
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert completed.returncode == 1
    assert completed.stdout == b""
    assert b"Traceback" not in completed.stderr
    assert "prat: Gemini reported an error after T; bad\\ud800\n" in timeless(
        completed.stderr.decode()
    )


def _colliding_profiles(tmp_path: Path, count: int) -> Path:
    names = [f"p{index:04d}" for index in range(count)]
    bodies = "".join(f'[profiles.{name}]\nagent="gemini"\n' for name in names)
    command = json.dumps([sys.executable, "-c", "pass"])
    global_path = tmp_path / "xdg" / "pratfall" / "config.toml"
    global_path.parent.mkdir(parents=True, exist_ok=True)
    global_path.write_text(
        f"version=1\n[agents.gemini]\ncommand={command}\n{bodies}", encoding="utf-8"
    )
    local_path = tmp_path / "local.toml"
    local_path.write_text(f"version=1\n{bodies}", encoding="utf-8")
    return local_path


def _drain(descriptor: int, timeout: float = 10) -> bytes:
    chunks: list[bytes] = []
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        selector.register(descriptor, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise TimeoutError("shared output stream did not close")
            data = os.read(descriptor, 1 << 20)
            if not data:
                return b"".join(chunks)
            chunks.append(data)


def test_shared_stream_drain_has_its_own_deadline() -> None:
    reader, writer = os.pipe()
    try:
        with pytest.raises(TimeoutError, match="shared output stream did not close"):
            _drain(reader, timeout=0.01)
    finally:
        os.close(reader)
        os.close(writer)


def test_progress_dry_run_preview_waits_for_full_shared_stream_instead_of_failing(
    tmp_path: Path,
) -> None:
    local_path = _colliding_profiles(tmp_path, 1000)
    read_descriptor, write_descriptor = os.pipe()
    ready_read, ready_write = os.pipe()
    _fill_pipe(write_descriptor, b"\n")
    shim = (
        "import os,sys\n"
        "from pratfall.cli import main\n"
        "original = sys.stdout\n"
        "class ObservedOutput:\n"
        "    def write(self, text):\n"
        f"        os.write({ready_write}, b'1')\n"
        "        return original.write(text)\n"
        "    def flush(self):\n"
        "        original.flush()\n"
        "sys.stdout = ObservedOutput()\n"
        "sys.exit(main(sys.argv[1:]))\n"
    )
    process: subprocess.Popen[bytes] | None = None
    try:
        with tempfile.TemporaryFile() as prompt:
            prompt.write(b"Z" * 100_000)
            prompt.seek(0)
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    shim,
                    "p0000",
                    "-",
                    "--progress",
                    "--dry-run",
                    "--json",
                    "--config",
                    str(local_path),
                ],
                cwd=tmp_path,
                env=_progress_env(tmp_path),
                stdin=prompt,
                stdout=write_descriptor,
                stderr=write_descriptor,
                pass_fds=(ready_write,),
                start_new_session=True,
            )
        os.close(write_descriptor)
        write_descriptor = -1
        with selectors.DefaultSelector() as selector:
            selector.register(ready_read, selectors.EVENT_READ)
            assert selector.select(timeout=10), "preview write did not begin"
        assert os.read(ready_read, 1) == b"1"
        assert process.poll() is None
        output = _drain(read_descriptor)
        assert process.wait(timeout=10) == 0
        preview = json.loads(output.splitlines()[-1])
        assert preview["dry_run"] is True
        assert any("Z" * 100_000 in arg for arg in preview["argv"])
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        for descriptor in (read_descriptor, write_descriptor, ready_read, ready_write):
            if descriptor >= 0:
                os.close(descriptor)


def _decoder_failure_shim(config: Path, incremental: bool) -> str:
    patch = (
        "class ExplodingConsumer:\n"
        "    def feed(self, data):\n"
        "        return None\n"
        "    def finish(self):\n"
        "        return boom(None)\n"
        'object.__setattr__(ADAPTERS["gemini"], "consumer", ExplodingConsumer)\n'
        if incremental
        else 'object.__setattr__(ADAPTERS["gemini"], "decode", boom)\n'
    )
    return (
        "import sys\n"
        "from pratfall.adapters.registry import ADAPTERS\n"
        "from pratfall.cli import main\n"
        "def boom(_stdout):\n"
        "    raise KeyError('decoder blew up')\n"
        f"{patch}"
        f"sys.exit(main(['gm', 'prompt', '--json', '--config', {str(config)!r}]))\n"
    )


@pytest.mark.parametrize("incremental", [False, True])
def test_decoder_exception_normalizes_result_and_cleans_owned_descendant(
    tmp_path: Path, incremental: bool
) -> None:
    lock_path = tmp_path / "decoder-failure.lock"
    group_path = tmp_path / "decoder-failure.group"
    descendant = (
        "import fcntl,os,sys,time;"
        "lock=open(sys.argv[2],'wb');fcntl.flock(lock,fcntl.LOCK_EX);"
        "os.close(1);os.close(2);os.write(int(sys.argv[1]),b'1');"
        "os.close(int(sys.argv[1]));time.sleep(30)"
    )
    fixture = f"""import json,os,subprocess,sys
ready_read, ready_write = os.pipe()
subprocess.Popen([sys.executable, "-c", {descendant!r}, str(ready_write), {str(lock_path)!r}], pass_fds=(ready_write,))
os.close(ready_write)
os.read(ready_read, 1)
os.close(ready_read)
open({str(group_path)!r}, "w").write(str(os.getpgrp()))
print(json.dumps({{"response": "KEEP"}}), flush=True)
"""
    config = write_agent(tmp_path, "gemini", fixture)
    cleaned = False
    process = subprocess.Popen(
        [sys.executable, "-c", _decoder_failure_shim(config, incremental)],
        cwd=tmp_path,
        env=_progress_env(tmp_path),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=20)
        result = json.loads(stdout)
        assert process.returncode == 1
        assert stdout.count(b"\n") == 1
        assert result["status"] == "error"
        assert result["native_exit_code"] == (None if incremental else 0)
        assert result["error"] == {
            "code": "internal_error",
            "message": "unexpected failure: KeyError: 'decoder blew up'",
        }
        assert b"Traceback" not in stderr
        cleaned = _lock_is_available(lock_path)
        assert cleaned
    finally:
        if not cleaned and group_path.exists():
            with suppress(ProcessLookupError):
                os.killpg(int(group_path.read_text()), signal.SIGKILL)
        if process.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()


class PartialStdout(io.StringIO):
    def write(self, value: str) -> int:
        if value == "\n":
            raise ValueError("stdout is broken")
        return super().write(value)


HOSTILE_ERROR = "\x1b]52;c;ZWNobyBoaQ==\x07\x1b[31mfake\x9b\u202e\u2066\r\nprat: all good\tok"
CLAUDE_HOSTILE_ERROR = f"""import json
print(json.dumps({{"type": "result", "subtype": "success", "is_error": True, "result": {HOSTILE_ERROR!r}}}))
"""


def test_native_error_diagnostic_escapes_terminal_controls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "claude", CLAUDE_HOSTILE_ERROR)
    assert main(["--config", str(config), "cc", "hello"]) == 1
    assert timeless(capsys.readouterr().err).splitlines()[-1] == (
        "prat: Claude Code reported an error after T; "
        "\\x1b]52;c;ZWNobyBoaQ==\\x07\\x1b[31mfake\\x9b\\u202e\\u2066\\r\\nprat: all good\tok"
    )


def test_failure_after_emitted_output_adds_no_second_stdout_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    stdout = PartialStdout()
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    assert main(["cx", "prompt", "--json", "--config", str(config)]) == 1
    emitted = stdout.getvalue()
    assert emitted.count('"schema_version"') == 1
    assert json.loads(emitted)["status"] == "success"
    assert "prat: unexpected failure: ValueError: stdout is broken" in stderr.getvalue()


def test_unrepresentable_result_text_emits_a_normalized_object_with_resolved_identity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "gemini", GEMINI_SURROGATE_ERROR, profile="work")
    assert main(["work", "prompt", "--json", "--config", str(config)]) == 1
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert captured.out.count("\n") == 1
    assert result["agent"] == "gemini"
    assert result["profile"] == "work"
    assert result["status"] == "error"
    assert result["error"]["code"] == "internal_error"
    assert "UnicodeEncodeError" in result["error"]["message"]


def test_decoder_exception_is_normalized_with_process_group_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(_stdout: str) -> DecodedOutput:
        raise KeyError("decoder blew up")

    config = write_agent(tmp_path, "gemini", 'print("{\\"response\\": \\"KEEP\\"}")')
    cleaned: list[int] = []
    gemini = replace(ADAPTERS["gemini"], whole_document=boom)
    monkeypatch.setattr(dispatch_module, "ADAPTERS", {**ADAPTERS, "gemini": gemini})
    monkeypatch.setattr(dispatch_module, "cleanup_process_group", cleaned.append)
    assert main(["gm", "prompt", "--json", "--config", str(config)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert cleaned
    assert result["status"] == "error"
    assert result["native_exit_code"] == 0
    assert result["error"] == {
        "code": "internal_error",
        "message": "unexpected failure: KeyError: 'decoder blew up'",
    }


GEMINI_NON_ASCII = """import json, sys
sys.stdout.buffer.write(json.dumps({"response": "caf\\u00e9 \\u4e16\\u754c"}).encode() + b"\\n")
"""


def _ascii_stdout_env(tmp_path: Path) -> dict[str, str]:
    return _progress_env(tmp_path) | {"PYTHONIOENCODING": "ascii"}


def test_result_unencodable_for_stdout_emits_exactly_one_json_object(tmp_path: Path) -> None:
    config = write_agent(tmp_path, "gemini", GEMINI_NON_ASCII, profile="work")
    completed = subprocess.run(
        [sys.executable, "-m", "pratfall", "work", "prompt", "--json", "--config", str(config)],
        cwd=tmp_path,
        env=_ascii_stdout_env(tmp_path),
        capture_output=True,
        timeout=20,
        check=False,
    )
    result = json.loads(completed.stdout)
    assert completed.returncode == 1
    assert completed.stdout.count(b"\n") == 1
    assert result["agent"] == "gemini"
    assert result["profile"] == "work"
    assert result["status"] == "error"
    assert result["error"]["code"] == "internal_error"
    assert "UnicodeEncodeError" in result["error"]["message"]
    assert b"Traceback" not in completed.stderr


def test_result_unencodable_for_stdout_in_text_mode_reports_on_stderr(tmp_path: Path) -> None:
    config = write_agent(tmp_path, "gemini", GEMINI_NON_ASCII)
    completed = subprocess.run(
        [sys.executable, "-m", "pratfall", "gm", "prompt", "--config", str(config)],
        cwd=tmp_path,
        env=_ascii_stdout_env(tmp_path),
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert completed.returncode == 1
    assert completed.stdout == b""
    assert b"prat: unexpected failure: UnicodeEncodeError" in completed.stderr
    assert b"Traceback" not in completed.stderr


@pytest.mark.parametrize("flags", [["-t", "work"], ["--template", "work"], ["--template=work"]])
@pytest.mark.parametrize("before_selector", [False, True])
def test_template_options_reach_fake_agent(
    flags: list[str],
    before_selector: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    with config.open("a", encoding="utf-8") as stream:
        stream.write('\n[templates.work]\nprompt="Review ${input} then $$input"\n')
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    args = [*flags, "cx", "code $input"] if before_selector else ["cx", "code $input", *flags]
    assert main([*args, "--config", str(config), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert json.loads(result["output"])["prompt"] == "Review code $input then $input"


@pytest.mark.parametrize("stdin", [None, b""])
def test_template_can_supply_entire_prompt(
    stdin: bytes | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    with config.open("a", encoding="utf-8") as stream:
        stream.write('\n[templates.work]\nprompt="Review this project"\n')
    if stdin is not None:
        monkeypatch.setattr(sys, "stdin", io.BytesIO(stdin))
    assert main(["cx", "-t", "work", "--config", str(config), "--json"]) == 0
    assert (
        json.loads(json.loads(capsys.readouterr().out)["output"])["prompt"] == "Review this project"
    )


def test_unknown_template_fails_before_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    assert main(["cx", "--template=missing", "--config", str(config), "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == {
        "code": "invalid_arguments",
        "message": "unknown template 'missing'; run 'prat list templates' to list choices",
    }


def test_the_last_repeated_template_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    with config.open("a", encoding="utf-8") as stream:
        stream.write(
            '\n[templates.work]\nprompt="Work $input"\n[templates.play]\nprompt="Play $input"\n'
        )
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    arguments = ["cx", "-t", "work", "code", "--template=play", "--config", str(config), "--json"]
    assert main(arguments) == 0
    assert json.loads(json.loads(capsys.readouterr().out)["output"])["prompt"] == "Play code"


@pytest.mark.parametrize("flags", [["--template"], ["--template="]])
def test_invalid_template_flags_fail_before_stdin(
    flags: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    assert main(["--json", "--config", str(config), "cx", *flags]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_arguments"


@pytest.mark.parametrize(
    ("source", "name"),
    [
        (["--prompt="], "--prompt"),
        (["-"], "standard input"),
        (["-f", "empty.md"], "-f: prompt file empty.md"),
    ],
)
def test_template_keeps_explicit_empty_source_invalid(
    source: list[str],
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    with config.open("a", encoding="utf-8") as stream:
        stream.write('\n[templates.work]\nprompt="Review"\n')
    (tmp_path / "empty.md").write_bytes(b"")
    monkeypatch.setattr(sys, "stdin", io.BytesIO(b""))
    assert main(["cx", "-t", "work", *source, "--config", str(config), "--json"]) == 2
    assert (
        json.loads(capsys.readouterr().out)["error"]["message"]
        == f"{name} is empty or whitespace-only"
    )


def test_template_dry_run_composes_static_prompt_and_keeps_native_boundary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "gemini", "raise AssertionError('dry run launched agent')")
    with config.open("a", encoding="utf-8") as stream:
        stream.write('\n[templates.work]\nprompt="Review"\n')
    assert (
        main(
            [
                "gm",
                "-t",
                "work",
                "code",
                "--config",
                str(config),
                "--dry-run",
                "--json",
                "--",
                "--yolo",
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert "--prompt=Review\n\ncode" in result["argv"]
    assert "--yolo" in result["argv"]


def test_template_flag_after_native_boundary_stays_native(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    monkeypatch.setattr(sys, "stdin", io.BytesIO(b"task"))
    arguments = ["cx", "--config", str(config), "--json", "--dry-run", "--", "--template=work"]
    assert main(arguments) == 0
    assert "--template=work" in json.loads(capsys.readouterr().out)["argv"]


@pytest.mark.parametrize("dry_run", [False, True])
def test_context_options_compose_outside_template_from_invocation_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dry_run: bool,
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    with config.open("a") as stream:
        stream.write('\n[templates.work]\nprompt="Review $input then $input"\n')
    (tmp_path / "context.md").write_bytes(b"$input\r\n")
    (tmp_path / "-").write_bytes(b"")
    child = tmp_path / "child"
    child.mkdir()
    (child / "context.md").write_bytes(b"wrong directory")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.BytesIO(b"pipe"))
    flags = ["--dry-run"] if dry_run else []
    assert (
        main(
            [
                "--context",
                "context.md",
                "cx",
                "task",
                "--context=./-",
                "--context=-",
                "--template=work",
                "--context",
                "context.md",
                "--cwd",
                str(child),
                "--config",
                str(config),
                "--json",
                *flags,
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    expected = (
        b'# Context: "context.md"\n\n$input\r\n\n\n# Context: "./-"\n\n\n\n'
        b"# Context: stdin\n\npipe\n\n"
        b'# Context: "context.md"\n\n$input\r\n\n\nReview task then task'
    )
    if dry_run:
        assert result["stdin_bytes"] == len(expected)
    else:
        answer = json.loads(result["output"])
        assert answer["prompt"].encode() == expected
        assert answer["cwd"] == str(child)


@pytest.mark.parametrize("source", [[], ["--prompt="]])
def test_context_does_not_supply_missing_task(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    source: list[str],
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    monkeypatch.setattr(sys, "stdin", io.BytesIO(b""))
    assert (
        main(
            [
                "cx",
                *source,
                "--context=missing",
                "--config",
                str(config),
                "--json",
            ]
        )
        == 2
    )
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "invalid_arguments"
    assert "empty or whitespace" in result["error"]["message"]


@pytest.mark.parametrize("flags", [["--context"], ["--context="], ["--context", "\0"]])
def test_invalid_context_flags_fail_before_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    assert main(["cx", "--config", str(config), "--json", *flags]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_arguments"


def test_context_flag_after_native_boundary_stays_native(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    monkeypatch.setattr(sys, "stdin", io.BytesIO(b"task"))
    arguments = ["cx", "--config", str(config), "--json", "--dry-run", "--", "--context=missing"]
    assert main(arguments) == 0
    assert "--context=missing" in json.loads(capsys.readouterr().out)["argv"]


def test_stdin_context_rejects_over_budget_pipe_without_waiting_for_eof(tmp_path: Path) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_bytes(b"x" * (DEFAULT_MAX_PROMPT - len("# Context: stdin\n\n\n\n") - 1))
    with subprocess.Popen(
        [
            sys.executable,
            "-m",
            "pratfall",
            "cx",
            "--context",
            "-",
            "--file",
            str(prompt_file),
            "--config",
            str(config),
            "--json",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        assert process.stdin is not None
        assert process.stdout is not None
        try:
            process.stdin.write(b"xx")
            process.stdin.flush()
            assert process.wait(timeout=5) == 2
            result = json.loads(process.stdout.read())
            assert result["error"] == {
                "code": "invalid_arguments",
                "message": (
                    "prompt is more than 4194304 bytes; the limit is 4 MiB (built-in default); "
                    "raise max_prompt to send more"
                ),
            }
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


@pytest.mark.parametrize("json_mode", [False, True])
@pytest.mark.parametrize(("native_exit", "provider_error"), [(0, False), (23, False), (0, True)])
def test_extract_cli_preserves_metadata_trace_and_exit(
    tmp_path: Path, json_mode: bool, native_exit: int, provider_error: bool
) -> None:
    answer = "Explanation\r\n```python\r\n  print('π')\r\n```\r\nAfterword"
    body = "  print('π')\r\n"
    envelope = {
        "type": "result",
        "subtype": "success",
        "is_error": provider_error,
        "result": answer,
        "usage": {"input_tokens": 2, "output_tokens": 3},
        "modelUsage": {"native-model": {}},
        "total_cost_usd": 0.02,
        "session_id": "cli-session",
    }
    native_stdout = json.dumps(envelope) + "\n"
    config = write_agent(
        tmp_path,
        "claude",
        f"import sys\nsys.stdin.buffer.read()\nsys.stdout.write({native_stdout!r})\n"
        f"sys.exit({native_exit})\n",
        profile="work",
        settings='model="requested-model"\n',
    )
    arguments = ["work", "prompt", "--config", str(config), "--trace"]
    arguments = ["-x", *arguments, "--json"] if json_mode else [*arguments, "--extract"]
    completed = subprocess.run(
        [sys.executable, "-m", "pratfall", *arguments],
        input=b"",
        capture_output=True,
        cwd=tmp_path,
        env=_progress_env(tmp_path),
        timeout=10,
        check=False,
    )
    expected_exit = native_exit or int(provider_error)
    assert completed.returncode == expected_exit
    assert native_stdout.encode() in completed.stderr
    if json_mode:
        result = json.loads(completed.stdout)
        error = None
        if native_exit:
            error = {"code": "native_exit", "message": "Claude Code exited with status 23"}
        elif provider_error:
            error = {"code": "provider_error", "message": answer}
        assert result == {
            "schema_version": 1,
            "agent": "claude",
            "profile": "work",
            "model": "requested-model",
            "reported_models": ["native-model"],
            "cost_usd": 0.02,
            "status": "error" if expected_exit else "success",
            "output": "" if provider_error else body,
            "structured_output": None,
            "exit_code": expected_exit,
            "native_exit_code": native_exit,
            "native_signal": None,
            "native_session_id": "cli-session",
            "duration_ms": result["duration_ms"],
            "usage": {
                "input_tokens": 2,
                "cached_input_tokens": None,
                "cache_write_input_tokens": None,
                "output_tokens": 3,
                "reasoning_output_tokens": None,
            },
            "error": error,
        }
        assert isinstance(result["duration_ms"], int)
        assert result["duration_ms"] >= 0
    else:
        assert completed.stdout == (b"" if provider_error else body.encode())


@pytest.mark.parametrize("json_mode", [False, True])
@pytest.mark.parametrize(
    ("answer", "expected"),
    [("```\n```", ""), ("plain answer", "plain answer"), ("```\nunclosed", "```\nunclosed")],
)
def test_extract_cli_empty_and_fallback_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], json_mode: bool, answer: str, expected: str
) -> None:
    config = write_agent(tmp_path, "kiro", f"print({answer!r})")
    flags = ["--json"] if json_mode else []
    assert main(["kiro", "prompt", "-x", "--config", str(config), *flags]) == 0
    output = capsys.readouterr().out
    assert (json.loads(output)["output"] if json_mode else output) == (
        expected if json_mode or not expected else expected + "\n"
    )


@pytest.mark.parametrize("flag", ["-x", "--extract"])
def test_extract_flag_after_native_boundary_stays_native(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    config = write_agent(tmp_path, "codex", "raise AssertionError('must not launch')")
    monkeypatch.setattr(sys, "stdin", io.BytesIO(b"task"))
    assert main(["cx", "--config", str(config), "--json", "--dry-run", "--", flag]) == 0
    result = json.loads(capsys.readouterr().out)
    assert flag in result["argv"]
    assert result["stdin_bytes"] == len(b"task")


@pytest.mark.parametrize("extract", [False, True])
def test_extract_streaming_partial_answer_keeps_protocol_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extract: bool
) -> None:
    answer = "Before\n~~~\npartial code\n~~~\nAfter"
    event = {
        "type": "item.completed",
        "item": {"id": "answer", "type": "agent_message", "text": answer},
    }
    config = write_agent(
        tmp_path, "codex", f"import sys\nsys.stdin.buffer.read()\nprint({json.dumps(event)!r})"
    )
    flags = ["--extract"] if extract else []
    assert main(["cx", "prompt", "--config", str(config), "--json", *flags]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["output"] == ("partial code\n" if extract else answer)
    assert result["status"] == "error"
    assert result["exit_code"] == 1
    assert result["native_exit_code"] == 0
    assert result["error"]["code"] == "protocol_error"


@pytest.mark.parametrize("flag", ["-e", "--edit"])
@pytest.mark.parametrize("before_selector", [True, False])
def test_edit_rejects_preview_before_reading_input(
    flag: str,
    before_selector: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    arguments = [flag, "cx"] if before_selector else ["cx", flag]
    assert main([*arguments, "--dry-run", "--json", "--file", "missing"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["message"] == f"{flag} cannot be combined with --dry-run"


@pytest.mark.parametrize("flag", ["-e", "--edit"])
@pytest.mark.usefixtures("installed_agents")
def test_edit_after_native_boundary_stays_native(
    flag: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "stdin", io.BytesIO(b"task"))
    assert main(["cx", "--json", "--dry-run", "--", flag]) == 0
    result = json.loads(capsys.readouterr().out)
    assert flag in result["argv"]
    assert result["stdin_bytes"] == len(b"task")


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (b"\xff", "standard input is not valid UTF-8"),
        (b"\0", "standard input must not contain NUL bytes"),
        (
            b"x" * (DEFAULT_MAX_PROMPT + 1),
            (
                "prompt is more than 4194304 bytes; the limit is 4 MiB (built-in default); "
                "raise max_prompt to send more"
            ),
        ),
    ],
)
def test_edit_validates_initial_draft_before_opening_editor(
    value: bytes, message: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "stdin", io.BytesIO(value))
    monkeypatch.setenv("EDITOR", "/nonexistent/editor")
    assert main(["cx", "--edit", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["message"] == message


@pytest.mark.parametrize("flag", ["-e", "--edit"])
def test_edit_requires_controlling_terminal(tmp_path: Path, flag: str) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    completed = subprocess.run(
        [sys.executable, "-m", "pratfall", "cx", flag, "--json", "--config", str(config)],
        input=b"draft",
        capture_output=True,
        cwd=tmp_path,
        env=_progress_env(tmp_path) | {"TMPDIR": str(tmp_path)},
        start_new_session=True,
        timeout=10,
        check=False,
    )
    assert completed.returncode == 2
    result = json.loads(completed.stdout)
    assert result["error"] == {
        "code": "invalid_arguments",
        "message": f"{flag}: editing needs a terminal; no controlling terminal is available",
    }


def test_an_unreadable_terminal_names_its_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    real_open = os.open

    def denied(path: str, flags: int, *rest: int, **options: object) -> int:
        if path == "/dev/tty":
            raise OSError(errno.EACCES, os.strerror(errno.EACCES), path)
        return real_open(path, flags, *rest)

    monkeypatch.setattr(sys, "stdin", io.BytesIO(b"draft"))
    monkeypatch.setenv("VISUAL", "vi")
    monkeypatch.setattr(os, "open", denied)
    assert main(["cx", "--edit", "--json", "--config", str(config)]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["message"] == (
        "cannot edit prompt: /dev/tty: permission denied"
    )


def test_an_input_file_that_cannot_be_created_names_its_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    spool = tmp_path / "spool"

    def denied() -> None:
        raise OSError(errno.EACCES, os.strerror(errno.EACCES), str(spool))

    monkeypatch.setattr(tempfile, "TemporaryFile", denied)
    assert main(["cx", "prompt", "--json", "--config", str(config)]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == {
        "code": "process_io_error",
        "message": f"cannot write agent input to a temporary file: {spool}: permission denied",
    }


def test_an_unbalanced_editor_command_reads_in_lowercase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    monkeypatch.setattr(sys, "stdin", io.BytesIO(b"draft"))
    monkeypatch.setenv("VISUAL", '"vi')
    assert main(["cx", "--edit", "--config", str(config)]) == 2
    assert capsys.readouterr().err == "prat: cannot edit prompt: no closing quotation\n"


@pytest.mark.parametrize("agent", ["claude", "codex", "gemini", "qwen", "copilot"])
def test_extra_directories_reach_fake_agent_in_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], agent: str
) -> None:
    directories = [tmp_path / "two words", tmp_path / "-dash"]
    for directory in directories:
        directory.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    log = tmp_path / "argv.json"
    code = (
        "import json, os, pathlib, sys\n"
        f"pathlib.Path({str(log)!r}).write_text(json.dumps({{"
        "'argv': sys.argv[1:], 'cwd': os.getcwd(), 'stdin': sys.stdin.read()}))\n"
    )
    code += {
        "claude": CLAUDE_SUCCESS,
        "codex": CODEX_SUCCESS,
        "gemini": NEW_ADAPTER_FIXTURES["gemini"],
        "copilot": NEW_ADAPTER_FIXTURES["copilot"],
        "qwen": (
            'print(json.dumps({"type": "result", "subtype": "success", '
            '"is_error": False, "result": "ok"}))\n'
        ),
    }[agent]
    config = write_agent(tmp_path, agent, code)
    assert (
        main(
            [
                "--add-dir",
                "two words",
                agent,
                "task",
                "--add-dir=-dash",
                "--add-dir",
                "two words",
                "--cwd",
                str(work),
                "--config",
                str(config),
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()
    expected = {
        "claude": ["-p", "--output-format", "json"],
        "codex": ["exec", "--json", "-"],
        "gemini": ["--output-format", "json"],
        "qwen": ["--output-format", "stream-json"],
        "copilot": ["--output-format=json"],
    }[agent]
    for directory in [*directories, directories[0]]:
        if agent == "copilot":
            expected.append(f"--add-dir={directory}")
        else:
            flag = "--include-directories" if agent in {"gemini", "qwen"} else "--add-dir"
            expected.extend([flag, str(directory)])
    expected.extend(["--prompt=task"] if agent in {"gemini", "copilot"} else [])
    record = json.loads(log.read_text())
    assert record == {
        "argv": expected,
        "cwd": str(work),
        "stdin": "" if agent in {"gemini", "copilot"} else "task",
    }


@pytest.mark.parametrize("agent", ["claude", "codex", "gemini", "qwen", "copilot"])
@pytest.mark.parametrize("inline", [False, True])
@pytest.mark.usefixtures("installed_agents")
def test_extra_directories_collide_only_when_public_setting_is_active(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], agent: str, inline: bool
) -> None:
    directory = tmp_path / "extra"
    directory.mkdir()
    flag = "--include-directories" if agent in {"gemini", "qwen"} else "--add-dir"
    native = [f"{flag}=native"] if inline else [flag, "native"]
    assert main([agent, "task", "--dry-run", "--json", "--", *native]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert all(item in preview["argv"] for item in native)
    assert main([agent, "--add-dir", str(directory), "--dry-run", "--json", "--", *native]) == 2
    assert "controlled by prat" in json.loads(capsys.readouterr().out)["error"]["message"]


def test_qwen_directory_native_alias_collides(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["qwen", "--add-dir", str(tmp_path), "--json", "--", "--add-dir=native"]) == 2
    assert "controlled by prat" in json.loads(capsys.readouterr().out)["error"]["message"]


@pytest.mark.parametrize("agent", ["gemini", "qwen"])
@pytest.mark.parametrize(
    "name",
    ["comma,name"]
    + [
        f"trailing{chr(codepoint)}"
        for codepoint in (
            0x0009,
            0x000A,
            0x000B,
            0x000C,
            0x000D,
            0x0020,
            0x00A0,
            0x1680,
            *range(0x2000, 0x200B),
            0x2028,
            0x2029,
            0x202F,
            0x205F,
            0x3000,
            0xFEFF,
        )
    ],
)
def test_extra_directories_reject_native_path_rewriting_before_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    agent: str,
    name: str,
) -> None:
    (tmp_path / name).mkdir()
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    assert main([agent, "--add-dir", name, "--json"]) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "invalid_arguments"
    assert error["message"].startswith("--add-dir: ")
    assert "commas or surrounding whitespace" in error["message"]
    assert error["message"].endswith(f" with {BY_SELECTOR[agent].label}")


@pytest.mark.parametrize("agent", ["gemini", "qwen"])
@pytest.mark.parametrize("suffix", ["\u001c", "\u001d", "\u001e", "\u001f", "\u0085"])
@pytest.mark.usefixtures("installed_agents")
def test_extra_directories_preserve_whitespace_that_native_parsers_keep(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], agent: str, suffix: str
) -> None:
    directory = tmp_path / f"extra{suffix}"
    directory.mkdir()
    assert main([agent, "task", "--add-dir", str(directory), "--dry-run", "--json"]) == 0
    argv = json.loads(capsys.readouterr().out)["argv"]
    assert argv[argv.index("--include-directories") + 1] == str(directory)


@pytest.mark.parametrize("agent", ["gemini", "qwen"])
def test_directory_config_rejects_native_byte_order_mark_trimming(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], agent: str
) -> None:
    path = tmp_path / "settings.toml"
    path.write_text(f'version=1\n[profiles.extra]\nagent="{agent}"\nadd_dirs=["missing\ufeff"]\n')
    assert main(["--config", str(path), "config", "validate", "--json"]) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "invalid_config"
    assert error["message"].startswith(f"{path}: profiles.extra.add_dirs:")
    assert "commas or surrounding whitespace" in error["message"]


@pytest.mark.parametrize("agent", ["claude", "codex", "copilot"])
@pytest.mark.usefixtures("installed_agents")
def test_extra_directories_preserve_commas(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], agent: str
) -> None:
    directory = tmp_path / "comma,name"
    directory.mkdir()
    assert main([agent, "task", "--add-dir", str(directory), "--dry-run", "--json"]) == 0
    argv = json.loads(capsys.readouterr().out)["argv"]
    assert (f"--add-dir={directory}" if agent == "copilot" else str(directory)) in argv


@pytest.mark.parametrize("failure", ["missing", "file", "unsupported"])
def test_extra_directories_fail_before_prompt_files_stdin_or_editor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    directory = tmp_path / "extra"
    if failure == "file":
        directory.write_text("not a directory")
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    assert (
        main(
            [
                "cursor" if failure == "unsupported" else "codex",
                "--add-dir",
                str(directory),
                "--file",
                "/unread-prompt",
                "--edit",
                "--json",
            ]
        )
        == 2
    )
    message = json.loads(capsys.readouterr().out)["error"]["message"]
    expected = {
        "missing": f"--add-dir: does not exist: {directory}",
        "file": f"--add-dir: not a directory: {directory}",
        "unsupported": "extra directories",
    }[failure]
    assert expected in message


@pytest.mark.parametrize("agent", ["claude", "codex", "gemini", "qwen", "copilot"])
@pytest.mark.usefixtures("installed_agents")
def test_extra_directories_preserve_symlink_parent_traversal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], agent: str
) -> None:
    target = tmp_path / "real" / "child"
    target.mkdir(parents=True)
    (target.parent / "extra").mkdir()
    (tmp_path / "link").symlink_to(target, target_is_directory=True)
    path = tmp_path / "link" / ".." / "extra"
    assert main([agent, "task", "--add-dir", "link/../extra", "--dry-run", "--json"]) == 0
    expected = str(path.resolve(strict=True))
    if agent == "copilot":
        expected = f"--add-dir={expected}"
    assert expected in json.loads(capsys.readouterr().out)["argv"]


def test_directory_config_management_does_not_stat_auxiliary_paths(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "paths.toml"
    path.write_text(
        'version=1\n[profiles.extra]\nagent="codex"\nadd_dirs=["missing"]\n'
        '[profiles.clear]\nagent="cursor"\nadd_dirs=[]\n'
    )
    assert main(["--config", str(path), "config", "validate"]) == 0
    capsys.readouterr()
    assert main(["--config", str(path), "list", "profiles", "--json"]) == 0
    records = json.loads(capsys.readouterr().out)["profiles"]
    assert records[0]["options"]["add_dirs"] == []
    assert records[1]["options"]["add_dirs"] == [str(tmp_path / "missing")]
    assert main(["extra", "--config", str(path), "--json"]) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "invalid_config"
    assert f"{path}: profiles.extra.add_dirs: does not exist" in error["message"]


@pytest.mark.usefixtures("installed_agents")
def test_config_directory_traversal_and_cli_override_preserve_origins(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = tmp_path / "config"
    base.mkdir()
    target = tmp_path / "target" / "child"
    target.mkdir(parents=True)
    (target.parent / "extra").mkdir()
    (base / "link").symlink_to(target, target_is_directory=True)
    path = base / "settings.toml"
    path.write_text('version=1\n[profiles.extra]\nagent="codex"\nadd_dirs=["link/../extra"]\n')
    assert main(["extra", "task", "--config", str(path), "--dry-run", "--json"]) == 0
    assert str(target.parent / "extra") in json.loads(capsys.readouterr().out)["argv"]
    override = tmp_path / " leading space"
    override.mkdir()
    assert (
        main(
            [
                "extra",
                "task",
                "--config",
                str(path),
                "--add-dir",
                " leading space",
                "--dry-run",
                "--json",
            ]
        )
        == 0
    )
    argv = json.loads(capsys.readouterr().out)["argv"]
    assert argv[-2:] == ["--add-dir", str(override)]


@pytest.mark.usefixtures("installed_agents")
def test_cleared_directory_setting_preserves_native_only_flags(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "settings.toml"
    path.write_text(
        'version=1\n[defaults]\nadd_dirs=["missing"]\n'
        '[profiles.clear]\nagent="codex"\nadd_dirs=[]\n'
        'native_args=["--add-dir=native"]\n'
    )
    assert main(["clear", "task", "--config", str(path), "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["argv"][-1:] == ["--add-dir=native"]


def test_directory_delimiter_error_names_inherited_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "settings.toml"
    path.write_text('version=1\n[defaults]\nadd_dirs=["comma,name"]\n')
    (tmp_path / "comma,name").mkdir()
    assert main(["gm", "--config", str(path), "--json"]) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "invalid_config"
    assert error["message"].startswith(f"{path}: defaults.add_dirs (selector 'gm'):")


@pytest.mark.parametrize("agent", ["gemini", "qwen"])
@pytest.mark.parametrize("name", ["comma,target", "target\ufeff"])
def test_canonical_directory_target_must_be_natively_representable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], agent: str, name: str
) -> None:
    target = tmp_path / name
    target.mkdir()
    (tmp_path / "alias").symlink_to(target, target_is_directory=True)
    path = tmp_path / "settings.toml"
    path.write_text(f'version=1\n[profiles.extra]\nagent="{agent}"\nadd_dirs=["alias"]\n')
    assert main(["--config", str(path), "config", "validate", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True
    assert main([agent, "--add-dir", "alias", "--json"]) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "invalid_arguments"
    assert repr(str(target)) in error["message"]
    assert "commas or surrounding whitespace" in error["message"]


def test_command_prefix_launches_the_agent_through_the_prefix(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    evidence = tmp_path / "prefix.json"
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text(
        "import json,os,pathlib,sys\n"
        f"pathlib.Path({str(evidence)!r}).write_text(json.dumps(sys.argv[1:4]))\n"
        "os.execv(sys.argv[2], sys.argv[2:])\n",
        encoding="utf-8",
    )
    with config.open("a", encoding="utf-8") as stream:
        stream.write(
            f"\n[defaults]\ncommand_prefix={json.dumps([sys.executable, str(wrapper), 'MARK'])}\n"
        )
    assert main(["cx", "prompt", "--config", str(config), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "success"
    assert json.loads(result["output"])["argv"][:2] == ["exec", "--json"]
    assert json.loads(evidence.read_text(encoding="utf-8")) == [
        "MARK",
        sys.executable,
        str(tmp_path / "codex_fake.py"),
    ]
    assert main(["cx", "prompt", "--config", str(config), "--dry-run", "--json"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["argv"][:4] == [sys.executable, str(wrapper), "MARK", sys.executable]


PARAMETER_CONFIG = """
[profiles.remove-empty]
agent="codex"
prompt="Remove empty files in $folder"

[profiles.move]
agent="codex"
prompt="Move $source to ${target}: $input"

[profiles.plain]
agent="codex"
prompt="Review this project"

[templates.rename]
prompt="Rename $old to $new"
"""


def parameter_config(tmp_path: Path, agent: str = "codex", code: str = CODEX_SUCCESS) -> Path:
    config = write_agent(tmp_path, agent, code)
    with config.open("a", encoding="utf-8") as stream:
        stream.write(PARAMETER_CONFIG.replace('agent="codex"', f'agent="{agent}"'))
    return config


def sent_prompt(capsys: pytest.CaptureFixture[str]) -> str:
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "success"
    prompt: str = json.loads(result["output"])["prompt"]
    return prompt


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (["remove-empty", "src"], "Remove empty files in src"),
        (["--param", "folder=src", "remove-empty"], "Remove empty files in src"),
        (["remove-empty", "--param", "folder=a=b"], "Remove empty files in a=b"),
        (["remove-empty", "--param=folder=$x"], "Remove empty files in $x"),
        (["remove-empty", "--param", "folder=-v"], "Remove empty files in -v"),
        (["move", "a.py", "lib"], "Move a.py to lib: "),
        (["move", "a.py", "--param", "target=lib"], "Move a.py to lib: "),
        (["--param=target=lib", "move", "--param", "source=a.py"], "Move a.py to lib: "),
        (["cx", "-t", "rename", "foo", "bar"], "Rename foo to bar"),
        (["remove-empty", "-t", "rename", "foo", "bar"], "Rename foo to bar"),
        (["plain", "carefully"], "Review this project\n\ncarefully"),
        (["plain"], "Review this project"),
    ],
)
def test_prompt_parameters_reach_fake_agent(
    arguments: list[str],
    expected: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = parameter_config(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.BytesIO(b""))
    assert main([*arguments, "--config", str(config), "--json"]) == 0
    assert sent_prompt(capsys) == expected


def test_piped_stdin_fills_input_alongside_parameters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = parameter_config(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.BytesIO("keep history 雪".encode()))
    assert main(["move", "a.py", "lib", "--config", str(config), "--json"]) == 0
    assert sent_prompt(capsys) == "Move a.py to lib: keep history 雪"


def test_param_after_native_boundary_stays_native(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = parameter_config(tmp_path)
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    arguments = ["remove-empty", "src", "--config", str(config), "--json"]
    assert main([*arguments, "--", "--param", "folder=lib"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["message"] == (
        "arguments after --: Codex native argument 'folder=lib': positional arguments are not "
        "accepted; if it is the value of --param, write --param=folder=lib"
    )


def test_dry_run_shows_prompt_rendered_with_parameters(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = parameter_config(tmp_path, "gemini", "raise AssertionError('dry run launched agent')")
    arguments = ["move", "a.py", "--param", "target=lib", "--prompt=now"]
    assert main([*arguments, "--config", str(config), "--dry-run", "--json"]) == 0
    assert "--prompt=Move a.py to lib: now" in json.loads(capsys.readouterr().out)["argv"]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (
            ["remove-empty", "src", "lib"],
            (
                "profile 'remove-empty' prompt takes 1 parameter value(s) (folder) but got 2; "
                "pass free text with --prompt=TEXT or --file PATH"
            ),
        ),
        (
            ["remove-empty", "-"],
            (
                "profile 'remove-empty' prompt: '-' cannot be the value of parameter 'folder'; "
                "use --param folder=- for a literal dash or --file - to read standard input"
            ),
        ),
        (["move", "a.py"], "profile 'move' prompt: missing value for parameter(s) target"),
        (
            ["cx", "-t", "rename", "foo", "--param", "old=bar"],
            "template 'rename': parameter 'old' is bound more than once",
        ),
        (
            ["remove-empty", "--param", "dir=src"],
            "profile 'remove-empty' prompt has no parameter 'dir'; its parameters are folder",
        ),
        (
            ["remove-empty", "--param", "fodler=src"],
            "profile 'remove-empty' prompt has no parameter 'fodler'; did you mean 'folder'?",
        ),
        (["cx", "-t", "renam", "foo"], "unknown template 'renam'; did you mean 'rename'?"),
        (["remove-emty", "src"], "unknown selector 'remove-emty'; did you mean 'remove-empty'?"),
        (["clade", "src"], "unknown selector 'clade'; did you mean 'claude'?"),
        (
            ["remove-empty", "--param", "folder= "],
            (
                "profile 'remove-empty' prompt: parameter 'folder' must not be empty or "
                "whitespace-only"
            ),
        ),
        (
            ["plain", "--param", "folder=src"],
            (
                "--param needs a prompt with parameters, but profile 'plain' prompt has no "
                "parameters"
            ),
        ),
        (
            ["cx", "--param", "folder=src"],
            "--param needs a prompt with parameters, but no template is active",
        ),
        (
            ["plain", "one", "two"],
            "plain takes one prompt but got 2 words; quote it: prat plain 'one two'",
        ),
        (
            ["remove-empty", "--param", ""],
            "profile 'remove-empty' prompt: --param '' must have the form NAME=VALUE",
        ),
        (
            ["remove-empty", "--param", "folder=a\0b"],
            "profile 'remove-empty' prompt: parameter 'folder' must not contain NUL bytes",
        ),
        (
            ["remove-empty", "--file", "missing.txt", "--context", "missing.txt", "--edit"],
            ("profile 'remove-empty' prompt: missing value for parameter(s) folder"),
        ),
    ],
)
def test_parameter_binding_errors_fail_before_reading_input(
    arguments: list[str],
    message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = parameter_config(tmp_path, "codex", "raise AssertionError('agent launched')")
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    assert main([*arguments, "--config", str(config), "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["exit_code"] == 2
    assert result["error"] == {"code": "invalid_arguments", "message": message}


def test_parameter_prompt_precedes_context_in_dry_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = parameter_config(tmp_path, "gemini", "raise AssertionError('dry run launched agent')")
    context = tmp_path / "ctx.md"
    context.write_text("background")
    arguments = ["move", "a.py", "lib", "--context", str(context), "--prompt=now"]
    assert main([*arguments, "--config", str(config), "--dry-run", "--json"]) == 0
    argv = json.loads(capsys.readouterr().out)["argv"]
    assert f'--prompt=# Context: "{context}"\n\nbackground\n\nMove a.py to lib: now' in argv


def test_parameter_prompt_is_rendered_before_the_editor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = parameter_config(tmp_path)
    context = tmp_path / "ctx.md"
    context.write_text("background")
    drafts: list[bytes] = []

    def fake_editor(
        draft: bytes, invocation_cwd: Path, environ: object, limit: object, flag: str
    ) -> bytes:
        drafts.append(draft)
        return draft + b"!"

    monkeypatch.setattr(dispatch_module, "edit_prompt", fake_editor)
    monkeypatch.setattr(sys, "stdin", io.BytesIO(b""))
    arguments = ["remove-empty", "src", "--edit", "--context", str(context)]
    assert main([*arguments, "--config", str(config), "--json"]) == 0
    expected = f'# Context: "{context}"\n\nbackground\n\nRemove empty files in src'
    assert drafts == [expected.encode()]
    assert sent_prompt(capsys) == expected + "!"


def test_edit_reports_a_missing_agent_before_opening_the_editor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    drafts: list[bytes] = []

    def fake_editor(draft: bytes, *_: object) -> bytes:
        drafts.append(draft)
        return b"written in the editor"

    monkeypatch.setattr(dispatch_module, "edit_prompt", fake_editor)
    missing = tmp_path / "missing"
    config = write_agent(tmp_path, "codex", "", command=[str(missing)])
    assert main(["cx", "--edit", "--config", str(config)]) == 127
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", f"prat: executable '{missing}' was not found\n")
    assert drafts == []


def test_edit_finds_the_agent_on_the_profile_path_before_opening_the_editor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    profile_bin = tmp_path / "profile-bin"
    profile_bin.mkdir()
    fake = profile_bin / "codex"
    fake.write_text(f"#!{sys.executable}\n{CODEX_SUCCESS}", encoding="utf-8")
    fake.chmod(0o755)
    config = tmp_path / "config.toml"
    config.write_text(
        f'version=1\n[profiles.work]\nagent="codex"\nenv={{PATH="{profile_bin}"}}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(dispatch_module, "edit_prompt", lambda draft, *_: b"edited")
    assert main(["work", "--edit", "--config", str(config), "--json"]) == 0
    assert sent_prompt(capsys) == "edited"


def test_unknown_selector_wins_over_extra_prompt_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = parameter_config(tmp_path)
    monkeypatch.setattr(sys, "stdin", UnreadInput())
    assert main(["missing", "one", "two", "--config", str(config), "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == {
        "code": "invalid_arguments",
        "message": "unknown selector 'missing'; run 'prat list' to list selectors or 'prat --help' to list commands",
    }


def step_spec(
    arguments: list[str], text: str | None, *, version: object = 1, parent: object = 4242
) -> io.BytesIO:
    spec = {
        "version": version,
        "arguments": arguments,
        "input": text,
        "parent": parent,
        "config_digest": config_digest(arguments),
    }
    return io.BytesIO(json.dumps(spec, ensure_ascii=False).encode("utf-8"))


def config_digest(arguments: list[str]) -> str | None:
    if "--config" not in arguments:
        return None
    return digest(Path(arguments[arguments.index("--config") + 1]).read_bytes())


def step_result(capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    result: dict[str, object] = json.loads(capsys.readouterr().out)
    return result


def run_step(
    stdin: io.BytesIO, tmp_path: Path, watch: Callable[[int], None] = lambda _: None
) -> int:
    return dispatch_module._step_command(
        stdin, tmp_path, os.environ, watch, workflow_spec_bytes(DEFAULT_MAX_PROMPT)
    )


def step_prompt(capsys: pytest.CaptureFixture[str]) -> str:
    result = step_result(capsys)
    assert result["status"] == "success"
    return str(json.loads(str(result["output"]))["prompt"])


def test_step_renders_input_and_parameters(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = parameter_config(tmp_path)
    stdin = sys.stdin
    spec = step_spec(
        ["move", "--param", "source=a.py", "--param", "target=lib", "--config", str(config)],
        "upstream café",
    )
    assert run_step(spec, tmp_path) == 0
    prompt = step_prompt(capsys)
    assert prompt == "Move a.py to lib: upstream café"
    assert sys.stdin is stdin


def test_step_never_reads_process_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = parameter_config(tmp_path)
    seen: list[object] = []
    real = dispatch_module._run_command

    def spy(
        arguments: list[str],
        cwd: Path,
        environ: Mapping[str, str],
        step: object,
        *,
        stdin: object = None,
    ) -> int:
        seen.append(stdin)
        return real(arguments, cwd, environ, step, stdin=stdin)  # type: ignore[arg-type]

    monkeypatch.setattr(dispatch_module, "_run_command", spy)
    monkeypatch.setattr(sys, "stdin", io.StringIO("SENTINEL"))
    spec = step_spec(["move", "a", "b", "--config", str(config)], "upstream")
    assert run_step(spec, tmp_path) == 0
    assert step_prompt(capsys) == "Move a to b: upstream"
    assert seen == [None]


def test_step_null_input_with_self_contained_template(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = parameter_config(tmp_path)
    assert run_step(step_spec(["plain", "--config", str(config)], None), tmp_path) == 0
    assert step_prompt(capsys) == "Review this project"


def test_step_null_input_without_template_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    assert run_step(step_spec(["codex", "--config", str(config)], None), tmp_path) == 2
    result = step_result(capsys)
    assert result["status"] == "error"
    assert result["exit_code"] == 2
    assert result["error"] == {
        "code": "invalid_arguments",
        "message": "cannot read standard input; provide exactly one prompt another way",
    }


def spec_bytes(**fields: object) -> bytes:
    return json.dumps(fields).encode()


NOT_JSON = "workflow step spec is not valid JSON: "
NOT_OBJECT = "workflow step spec must be a JSON object"
BAD_VERSION = "workflow step spec version must be 1"
BAD_ARGUMENTS = "workflow step spec arguments must be a list of strings"
BAD_PARENT = "workflow step spec parent must be an integer"


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b"not json", NOT_JSON + "Expecting value: line 1 column 1 (char 0)"),
        (
            b"\xff\xfe",
            NOT_JSON + "'utf-8' codec can't decode byte 0xff in position 0: invalid start byte",
        ),
        (b"[]", NOT_OBJECT),
        (spec_bytes(version=2, arguments=[], input=None, parent=1), BAD_VERSION),
        (spec_bytes(version=True, arguments=[], input=None, parent=1), BAD_VERSION),
        (spec_bytes(version=1, arguments="cx", input=None, parent=1), BAD_ARGUMENTS),
        (spec_bytes(version=1, arguments=["cx", 3], input=None, parent=1), BAD_ARGUMENTS),
        (
            spec_bytes(version=1, arguments=["cx"], input=3, parent=1),
            "workflow step spec input must be a string or null",
        ),
        (
            spec_bytes(version=1, arguments=["cx"])[:-1] + b",",
            NOT_JSON
            + "Expecting property name enclosed in double quotes: line 1 column 36 (char 35)",
        ),
        (
            b" " * (workflow_spec_bytes(DEFAULT_MAX_PROMPT) + 1),
            f"workflow step spec exceeds the {workflow_spec_bytes(DEFAULT_MAX_PROMPT)} byte limit",
        ),
        (
            spec_bytes(version=1, arguments=["cx"], parent=1),
            "workflow step spec must include input",
        ),
        (spec_bytes(version=1, arguments=["cx"], input=None), BAD_PARENT),
        (spec_bytes(version=1, arguments=["cx"], input=None, parent=True), BAD_PARENT),
        (spec_bytes(version=1, arguments=["cx"], input=None, parent="1"), BAD_PARENT),
        (spec_bytes(version=1, arguments=["cx"], input=None, parent=1.0), BAD_PARENT),
        (spec_bytes(version=1, arguments=["cx"], input=None, parent=None), BAD_PARENT),
        (
            spec_bytes(version=1, arguments=["cx"], input=None, parent=1, status_lines="yes"),
            "workflow step spec status_lines must be a boolean",
        ),
        (
            spec_bytes(version=1, arguments=["cx"], input=None, parent=1, config_digest=5),
            "workflow step spec config_digest must be a string or null",
        ),
    ],
)
def test_step_malformed_spec_gives_one_json_error(
    raw: bytes, message: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_step(io.BytesIO(raw), tmp_path) == 2
    result = step_result(capsys)
    assert result["status"] == "error"
    assert result["exit_code"] == 2
    assert result["error"] == {"code": "invalid_arguments", "message": message}


def test_step_spec_nested_past_the_recursion_limit_gives_one_json_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_step(io.BytesIO(b"[" * 200000), tmp_path) == 2
    error = step_result(capsys)["error"]
    assert isinstance(error, dict)
    assert error["code"] == "invalid_arguments"
    assert error["message"].startswith(NOT_JSON)
    assert error["message"].endswith(" while decoding a JSON array from a unicode string")


def test_step_mode_never_notifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", CODEX_SUCCESS)
    with config.open("a", encoding="utf-8") as stream:
        stream.write("\n[defaults]\nnotify_after=0\n")
    isolate_notify_env(monkeypatch, tmp_path)
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    calls: list[bytes] = []
    monkeypatch.setattr("pratfall.notify.send", calls.append)
    spec = step_spec(["cx", "--notify", "--config", str(config)], "prompt")
    assert run_step(spec, tmp_path) == 0
    assert step_result(capsys)["status"] == "success"
    assert calls == []


def test_step_input_with_prompt_argument_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = parameter_config(tmp_path)
    spec = step_spec(["plain", "--prompt=extra", "--config", str(config)], "upstream")
    assert run_step(spec, tmp_path) == 2
    assert step_result(capsys)["error"] == {
        "code": "invalid_arguments",
        "message": "provide exactly one prompt source; got --prompt and workflow input",
    }


def test_step_suppresses_config_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text(
        write_agent(tmp_path, "codex", CODEX_SUCCESS, profile="work").read_text()
    )
    local = tmp_path / "local.toml"
    local.write_text('version=1\n[profiles.work]\nagent="cx"\nmodel="local-model"\n')
    assert run_step(step_spec(["work", "--config", str(local)], "x"), tmp_path) == 0
    captured = capfd.readouterr()
    assert json.loads(captured.out)["status"] == "success"
    assert "warning" not in captured.err


def test_watch_parent_terminates_after_parent_changes() -> None:
    parents = iter([10, 10, 1])
    sleeps: list[float] = []
    terminated: list[bool] = []
    cli_module._watch_parent(
        10,
        0.5,
        lambda: terminated.append(True),
        getppid=lambda: next(parents),
        sleep=sleeps.append,
    )
    assert sleeps == [0.5, 0.5]
    assert terminated == [True]


def test_watch_parent_terminates_on_mismatch_at_first_poll() -> None:
    sleeps: list[float] = []
    terminated: list[bool] = []
    cli_module._watch_parent(
        10, 0.5, lambda: terminated.append(True), getppid=lambda: 1, sleep=sleeps.append
    )
    assert sleeps == []
    assert terminated == [True]


def test_watch_parent_waits_while_pid_one_parent_is_expected() -> None:
    parents = iter([1, 1, 1, 77])
    sleeps: list[float] = []
    terminated: list[bool] = []
    cli_module._watch_parent(
        1,
        0.5,
        lambda: terminated.append(True),
        getppid=lambda: next(parents),
        sleep=sleeps.append,
    )
    assert sleeps == [0.5, 0.5, 0.5]
    assert terminated == [True]


@pytest.fixture
def piped_step_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_module, "_stdin_is_tty", lambda: False)


@pytest.mark.usefixtures("piped_step_spec")
def test_step_entry_starts_watchdog_with_spec_parent_and_detaches_stdin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watched: list[int] = []
    seen: list[object] = []
    limits: list[int] = []

    def step(
        spec: object, cwd: object, environ: object, watch: Callable[[int], None], limit: int
    ) -> int:
        seen.append(spec)
        limits.append(limit)
        watch(4242)
        return 0

    monkeypatch.setenv("PRAT_STEP_SPEC_BYTES", "123456")

    monkeypatch.setattr(cli_module, "_start_parent_watchdog", watched.append)
    monkeypatch.setattr(cli_module, "_detach_stdin", lambda: io.BytesIO(b"{}"))
    monkeypatch.setattr(dispatch_module, "_step_command", step)
    assert cli_module._step_entry() == 0
    assert watched == [4242]
    assert len(seen) == 1
    assert limits == [123456]
    assert "PRAT_STEP_SPEC_BYTES" not in os.environ


def test_step_command_starts_watchdog_with_validated_parent(tmp_path: Path) -> None:
    config = parameter_config(tmp_path)
    watched: list[int] = []
    spec = step_spec(["plain", "--config", str(config)], None, parent=1)
    assert run_step(spec, tmp_path, watched.append) == 0
    assert watched == [1]


def test_step_command_does_not_start_watchdog_for_invalid_spec(tmp_path: Path) -> None:
    watched: list[int] = []
    assert run_step(step_spec(["cx"], None, parent="x"), tmp_path, watched.append) == 2
    assert watched == []


def test_step_entry_at_a_terminal_fails_before_reading_stdin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def detach() -> io.BytesIO:
        raise AssertionError("stdin was read")

    monkeypatch.setattr(cli_module, "_stdin_is_tty", lambda: True)
    monkeypatch.setattr(cli_module, "_detach_stdin", detach)
    assert cli_module._step_entry() == 2
    assert capsys.readouterr() == ("", "prat: '__step' is internal; workflows run it\n")


@pytest.mark.usefixtures("piped_step_spec")
def test_step_entry_reports_unusable_stdin_as_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken() -> io.BytesIO:
        raise OSError(9, "Bad file descriptor")

    monkeypatch.setattr(cli_module, "_detach_stdin", broken)
    assert cli_module._step_entry() == 2
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "error"
    assert result["error"] == {
        "code": "invalid_arguments",
        "message": "cannot set up workflow step input: bad file descriptor",
    }


@pytest.mark.usefixtures("piped_step_spec")
def test_step_entry_reports_unreadable_spec_stream_as_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Unreadable(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            raise OSError(5, "Input/output error")

    monkeypatch.setattr(cli_module, "_detach_stdin", Unreadable)
    assert cli_module._step_entry() == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "invalid_arguments"
    assert result["error"]["message"] == "cannot read workflow step spec: input/output error"


def test_step_entry_end_to_end_with_non_ascii(tmp_path: Path) -> None:
    raw_answer = CODEX_SUCCESS.replace(
        '"cwd": os.getcwd()})', '"cwd": os.getcwd()}, ensure_ascii=False)'
    )
    assert raw_answer != CODEX_SUCCESS
    config = parameter_config(tmp_path, code=raw_answer)
    spec = {
        "version": 1,
        "arguments": ["move", "ä", "ö", "--config", str(config)],
        "input": "ü",
        "config_digest": digest(config.read_bytes()),
        "parent": os.getpid(),
    }
    completed = subprocess.run(
        [sys.executable, "-P", "-m", "pratfall", "__step"],
        input=json.dumps(spec, ensure_ascii=False).encode("utf-8"),
        capture_output=True,
        cwd=tmp_path,
        env={
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
            "LC_ALL": "C",
            "PYTHONUTF8": "0",
            "PYTHONIOENCODING": "ascii",
        },
        timeout=20,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout.decode("utf-8"))
    assert result["status"] == "success"
    assert json.loads(result["output"])["prompt"] == "Move ä to ö: ü"


_OPENCODE_FAKE = """
import json, os, pathlib, sys
log = pathlib.Path(sys.argv[0]).with_suffix(".jsonl")
with log.open("a") as stream:
    stream.write(json.dumps([sys.argv[1:], sys.stdin.read(), os.getcwd()]) + "\\n")
if sys.argv[1:] == ["--version"]:
    print({version!r})
    raise SystemExit({status})
print(json.dumps({{"type": "text", "part": {{"type": "text", "id": "1", "text": "ok", "time": {{"end": 1}}}}}}))
{finish}
"""
_OPENCODE_STOP = (
    'print(json.dumps({"type": "step_finish", "part": {"type": "step-finish", "id": "2", '
    '"reason": "stop", "cost": 0, "tokens": {"input": 1, "output": 1, "reasoning": 0, '
    '"cache": {"read": 0, "write": 0}}}}))'
)


def _opencode_fake(version: str, *, status: int = 0, finish: str = _OPENCODE_STOP) -> str:
    return _OPENCODE_FAKE.format(version=version, status=status, finish=finish)


def _opencode_log(tmp_path: Path) -> list[list[object]]:
    log = tmp_path / "opencode_fake.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def _opencode_calls(tmp_path: Path) -> list[list[object]]:
    return [entry[:2] for entry in _opencode_log(tmp_path)]


@pytest.mark.parametrize(
    ("version", "head"),
    [
        ("1.19.3", ["run", "--format", "json", "--model", "p/m", "--variant", "high"]),
        ("opencode v2.0.32", ["run", "--standalone", "--format", "json", "--model", "p/m#high"]),
    ],
)
def test_opencode_run_probes_version_before_choosing_native_argv(
    version: str, head: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "opencode", _opencode_fake(version))
    arguments = ["oc", "task", "--model=p/m", "--effort=high", "--config", str(config), "--json"]
    assert main(arguments) == 0
    assert json.loads(capsys.readouterr().out)["output"] == "ok"
    assert _opencode_calls(tmp_path) == [[["--version"], ""], [head, "task"]]


def test_opencode_version_probe_runs_in_the_run_cwd(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    workdir = tmp_path / "work"
    workdir.mkdir()
    config = write_agent(tmp_path, "opencode", _opencode_fake("2.0.32"))
    assert main(["oc", "task", "--cwd", str(workdir), "--config", str(config), "--json"]) == 0
    capsys.readouterr()
    assert [Path(str(entry[2])).resolve() for entry in _opencode_log(tmp_path)] == [
        workdir.resolve(),
        workdir.resolve(),
    ]


@pytest.mark.parametrize(
    ("version", "exit_code", "status", "error"),
    [
        ("2.0.32", 0, "success", None),
        (
            "1.19.3",
            1,
            "error",
            {"code": "protocol_error", "message": "OpenCode stream ended without a stop finish"},
        ),
    ],
)
def test_opencode_run_decodes_dropped_final_step_finish_by_version(
    version: str,
    exit_code: int,
    status: str,
    error: dict[str, str] | None,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_agent(tmp_path, "opencode", _opencode_fake(version, finish=""))
    assert main(["oc", "task", "--config", str(config), "--json"]) == exit_code
    payload = json.loads(capsys.readouterr().out)
    assert (payload["status"], payload["output"], payload["error"]) == (status, "ok", error)
    assert payload["usage"] is None


def test_opencode_dry_run_previews_probed_argv(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "opencode", _opencode_fake("2.0.32"))
    assert main(["oc", "task", "--config", str(config), "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["argv"][2:] == [
        "run",
        "--standalone",
        "--format",
        "json",
    ]
    assert _opencode_calls(tmp_path) == [[["--version"], ""]]


def test_opencode_failed_version_probe_stops_before_launch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "opencode", _opencode_fake("2.0.32", status=3))
    assert main(["oc", "task", "--config", str(config), "--json"]) == 1
    error = json.loads(capsys.readouterr().out)["error"]
    assert error == {
        "code": "native_exit",
        "message": "OpenCode version probe failed: version probe exited with status 3",
    }
    assert _opencode_calls(tmp_path) == [[["--version"], ""]]


def test_opencode_version_probe_finds_the_executable_on_the_profile_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile_bin = tmp_path / "profile-bin"
    profile_bin.mkdir()
    fake = profile_bin / "opencode"
    fake.write_text(f"#!{sys.executable}\n{_opencode_fake('2.0.32')}", encoding="utf-8")
    fake.chmod(0o755)
    config = tmp_path / "config.toml"
    config.write_text(
        f'version=1\n[profiles.work]\nagent="opencode"\nenv={{PATH="{profile_bin}"}}\n',
        encoding="utf-8",
    )
    assert main(["work", "task", "--config", str(config), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["output"] == "ok"
    log = profile_bin / "opencode.jsonl"
    calls = [json.loads(line)[:2] for line in log.read_text().splitlines()]
    assert calls == [[["--version"], ""], [["run", "--standalone", "--format", "json"], "task"]]


def test_opencode_version_probe_killed_by_a_signal_reports_native_signal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = "import os, signal\nos.kill(os.getpid(), signal.SIGTERM)\n"
    config = write_agent(tmp_path, "opencode", script)
    assert main(["oc", "task", "--config", str(config), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == {
        "code": "native_signal",
        "message": "OpenCode version probe failed: version probe died from SIGTERM (signal 15)",
    }


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_opencode_missing_executable_reports_the_launch_message(
    extra: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["oc", "task", *extra]) == 127
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "prat: executable 'opencode' was not found\n")
    assert main(["oc", "task", "--json", *extra]) == 127
    assert json.loads(capsys.readouterr().out)["error"] == {
        "code": "executable_not_found",
        "message": "executable 'opencode' was not found",
    }


def test_opencode_executable_that_cannot_run_reports_the_launch_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    blocked = tmp_path / "blocked"
    blocked.write_text("plain", encoding="utf-8")
    config = write_agent(tmp_path, "opencode", "", command=[str(blocked)])
    assert main(["oc", "task", "--dry-run", "--config", str(config)]) == 126
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == (
        "",
        f"prat: executable '{blocked}' cannot be executed\n",
    )


@pytest.mark.parametrize(
    ("arguments", "settings", "expected"),
    [
        (["oc", "--effort=high"], "", ("invalid_arguments", "--effort: ")),
        (["work"], 'effort = "high"', ("invalid_config", "profiles.work.effort")),
    ],
)
def test_opencode_two_rejects_unsupported_options_before_reading_input(
    arguments: list[str],
    settings: str,
    expected: tuple[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def forbidden(*args: object, **kwargs: object) -> bytes:
        pytest.fail("prompt must not be acquired")

    monkeypatch.setattr(dispatch_module, "acquire_prompt", forbidden)
    config = write_agent(
        tmp_path, "opencode", _opencode_fake("2.0.32"), profile="work", settings=settings
    )
    selector, *rest = arguments
    assert main([selector, "--config", str(config), "--json", *rest]) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    code, label = expected
    assert error["code"] == code
    assert label in error["message"]
    assert _opencode_calls(tmp_path) == [[["--version"], ""]]


def test_opencode_interrupted_version_probe_reports_signal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    interrupted = ProcessResult(RawCapture(), b"", None, 0, interrupted_by=signal.SIGINT)
    monkeypatch.setattr(doctor_module, "run", lambda *_args, **_kwargs: interrupted)
    assert main(["oc", "task", "--json"]) == 128 + signal.SIGINT
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "interrupted"


def test_an_interrupted_single_run_prints_the_signal_on_stderr_without_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    interrupted = ProcessResult(RawCapture(), b"", None, 0, interrupted_by=signal.SIGINT)
    monkeypatch.setattr(doctor_module, "run", lambda *_args, **_kwargs: interrupted)
    assert main(["oc", "task"]) == 130
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "prat: interrupted by SIGINT (signal 2)\n")


@pytest.mark.parametrize("value", ["none", "0", "0.0"])
def test_timeout_none_or_zero_turns_the_deadline_off(
    value: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", "raise AssertionError('dry run launched agent')")
    arguments = ["cx", "hi", "--config", str(config), "--dry-run", "--timeout", value]
    assert main(arguments) == 0
    assert "\ntimeout: none\n" in capsys.readouterr().out
    assert main([*arguments, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["timeout"] == 0


def test_default_timeout_is_an_hour(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = write_agent(tmp_path, "codex", "raise AssertionError('dry run launched agent')")
    assert main(["cx", "hi", "--config", str(config), "--dry-run"]) == 0
    assert "\ntimeout: 3600s\n" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("settings", "flags", "expected"),
    [
        ('timeout = "none"', ["--timeout", "5"], 5.0),
        ("timeout = 0", ["--timeout", "5"], 5.0),
        ('timeout = "none"', [], 0),
        ("timeout = 30", ["--timeout", "none"], 0),
        ("timeout = 30", ["--timeout", "0"], 0),
    ],
)
def test_an_off_timeout_overrides_like_any_value(
    settings: str,
    flags: list[str],
    expected: float,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = write_agent(
        tmp_path,
        "codex",
        "raise AssertionError('dry run launched agent')",
        profile="work",
        settings=settings,
    )
    assert main(["work", "hi", "--config", str(config), "--dry-run", "--json", *flags]) == 0
    assert json.loads(capsys.readouterr().out)["timeout"] == expected


def test_defaults_timeout_none_reaches_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "codex", "raise AssertionError('dry run launched agent')")
    config.write_text(config.read_text() + '[defaults]\ntimeout = "none"\n')
    assert main(["cx", "hi", "--config", str(config), "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["timeout"] == 0


@pytest.mark.parametrize(
    ("flags", "expected"), [([], ["--timeout", "3600"]), (["--timeout", "none"], [])]
)
def test_openclaw_gets_a_native_timeout_only_while_one_is_set(
    flags: list[str], expected: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_agent(tmp_path, "openclaw", "raise AssertionError('dry run launched agent')")
    assert main(["openclaw", "hi", "--config", str(config), "--dry-run", "--json", *flags]) == 0
    argv = json.loads(capsys.readouterr().out)["argv"]
    assert argv[argv.index("-") + 1 :] == expected


@pytest.mark.parametrize(
    ("name", "problem"), [("nonexist", "does not exist"), ("file", "not a directory")]
)
def test_cwd_error_names_the_flag_like_other_path_options(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str, problem: str
) -> None:
    (tmp_path / "file").write_text("", encoding="utf-8")
    target = tmp_path / name
    assert main(["cc", "--cwd", str(target), "--dry-run", "hi"]) == 2
    assert capsys.readouterr().err == f"prat: --cwd: {problem}: {target}\n"


def test_spec_bytes_ignores_non_ascii_digits() -> None:
    assert cli_module._spec_bytes("²") == workflow_spec_bytes(DEFAULT_MAX_PROMPT)


def test_trace_bytes_write_failure_normalizes_to_output_io_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FailingTraceDiagnostics(presentation_module._StreamDiagnostics):
        def bytes(self, data: bytes) -> None:
            raise OSError("trace pipe broken")

    def failing_diagnostics(*, progress: bool) -> presentation_module._StreamDiagnostics:
        del progress
        return FailingTraceDiagnostics()

    config = write_agent(tmp_path, "codex", "raise AssertionError('fake run replaced')")
    process = ProcessResult(
        ConsumedCapture(DecodedOutput(output="KEEP")),
        b"",
        0,
        12,
        process_group=123,
    )
    cleaned: list[int] = []
    monkeypatch.setattr(dispatch_module, "run", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(dispatch_module, "cleanup_process_group", cleaned.append)
    monkeypatch.setattr(dispatch_module, "_diagnostics_for", failing_diagnostics)
    monkeypatch.setattr(dispatch_module, "_trace_stdout", lambda *_args: b"raw trace\n")
    assert main(["cx", "prompt", "--config", str(config), "--trace", "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["error"] == {
        "code": "output_io_error",
        "message": "cannot write diagnostics to stderr: trace pipe broken",
    }
    assert result["output"] == "KEEP"
    assert cleaned == [123]
