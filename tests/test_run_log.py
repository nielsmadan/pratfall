import fcntl
import json
import os
import resource
import select
import signal
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cli_helpers import CLAUDE_SUCCESS, write_agent
from pratfall.cli import main
from pratfall.run_log import append_record

SOURCE = str(Path(__file__).resolve().parents[1] / "src")
BOOTSTRAP = "import sys\nfrom pratfall.cli import main\nraise SystemExit(main(sys.argv[1:]))"
CLAUDE_SESSION = """import json, sys
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "SECRET-ANSWER", "session_id": "session-1", "usage": {"input_tokens": 1, "output_tokens": 1}, "modelUsage": {"model-reported": {"inputTokens": 1, "outputTokens": 1}}}))
"""


@pytest.fixture
def log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "runs.jsonl"
    monkeypatch.setenv("PRATFALL_RUN_LOG", str(path))
    return path


def records(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def moment(value: object) -> datetime:
    assert isinstance(value, str)
    assert value.endswith("Z")
    return datetime.fromisoformat(value)


def child_env(tmp_path: Path, log: Path) -> dict[str, str]:
    return {
        "PATH": os.defpath,
        "PYTHONPATH": SOURCE,
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PRATFALL_RUN_LOG": str(log),
    }


def test_a_profile_run_logs_every_field(tmp_path: Path, log: Path) -> None:
    config = write_agent(tmp_path, "claude", CLAUDE_SESSION, profile="mine", settings='model="m"\n')
    before = datetime.now(UTC)
    assert main(["mine", "prompt", "--config", str(config)]) == 0
    after = datetime.now(UTC)
    text = log.read_text(encoding="utf-8")
    assert text.endswith("}\n")
    assert ", " not in text
    [record] = records(log)
    started, finished = moment(record.pop("started_at")), moment(record.pop("finished_at"))
    assert before.timestamp() - 0.001 <= started.timestamp() <= finished.timestamp()
    assert finished <= after
    duration = record.pop("duration_ms")
    assert isinstance(duration, int)
    assert duration > 0
    assert record == {
        "schema_version": 1,
        "agent": "claude",
        "profile": "mine",
        "model": "m",
        "reported_models": ["model-reported"],
        "native_session_id": "session-1",
        "status": "success",
        "exit_code": 0,
        "native_exit_code": 0,
        "native_signal": None,
        "error_code": None,
    }


def test_an_alias_logs_the_canonical_agent_and_null_metadata(tmp_path: Path, log: Path) -> None:
    config = write_agent(tmp_path, "claude", CLAUDE_SUCCESS)
    assert main(["cc", "prompt", "--config", str(config)]) == 0
    [record] = records(log)
    assert (record["agent"], record["profile"], record["model"]) == ("claude", None, None)
    assert (record["reported_models"], record["native_session_id"]) == ([], None)


@pytest.mark.parametrize(
    ("code", "arguments", "expected"),
    [
        ("raise SystemExit(3)", [], ("error", 3, 3, None, "native_exit")),
        (
            "import os; os.kill(os.getpid(), 9)",
            [],
            ("error", 137, None, "SIGKILL", "native_signal"),
        ),
        (
            "import time; time.sleep(30)",
            ["--timeout", "0.2"],
            ("timeout", 124, None, "SIGTERM", "timeout"),
        ),
    ],
)
def test_failed_runs_are_logged(
    tmp_path: Path,
    log: Path,
    code: str,
    arguments: list[str],
    expected: tuple[str, int, int | None, str | None, str],
) -> None:
    config = write_agent(tmp_path, "codex", code)
    assert main(["cx", "prompt", "--config", str(config), *arguments]) == expected[1]
    [record] = records(log)
    keys = ("status", "exit_code", "native_exit_code", "native_signal", "error_code")
    assert tuple(record[key] for key in keys) == expected


def test_an_interrupted_run_is_logged(tmp_path: Path, log: Path) -> None:
    ready = tmp_path / "ready"
    config = write_agent(
        tmp_path,
        "codex",
        f"import time\nfrom pathlib import Path\nPath({str(ready)!r}).touch()\ntime.sleep(30)\n",
    )
    process = subprocess.Popen(
        [sys.executable, "-c", BOOTSTRAP, "cx", "prompt", "--config", str(config)],
        cwd=tmp_path,
        env=child_env(tmp_path, log),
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
        process.communicate(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate()
    assert process.returncode == 143
    [record] = records(log)
    assert (record["status"], record["exit_code"]) == ("interrupted", 143)
    assert (record["native_signal"], record["error_code"]) == ("SIGTERM", "interrupted")


def test_a_failed_spawn_is_logged_as_an_error(tmp_path: Path, log: Path) -> None:
    broken = tmp_path / "broken"
    broken.write_text("#!/nonexistent/interpreter\n", encoding="utf-8")
    broken.chmod(0o755)
    config = write_agent(tmp_path, "codex", "", command=[str(broken)])
    exit_code = main(["cx", "prompt", "--config", str(config)])
    [record] = records(log)
    assert exit_code != 0
    assert (record["status"], record["exit_code"]) == ("error", exit_code)
    assert (record["native_exit_code"], record["native_signal"]) == (None, None)


def test_a_workflow_logs_one_line_per_executed_step(tmp_path: Path, log: Path) -> None:
    config = write_agent(
        tmp_path,
        "claude",
        "import sys\nif 'stop' in sys.stdin.read(): sys.exit(3)\n"
        'print(\'{"type":"result","subtype":"success","is_error":false,"result":"x","usage":{"input_tokens":1,"output_tokens":1}}\')\n',
    )
    config.write_text(
        config.read_text(encoding="utf-8")
        + '[profiles.first]\nagent="claude"\nprompt="go $input"\n'
        + '[profiles.second]\nagent="claude"\nprompt="stop $input"\n'
        + '[profiles.third]\nagent="claude"\nprompt="never $input"\n'
        + '[workflows.chain]\nsteps=[{name="a", profile="first"}, {name="b", profile="second"},'
        + ' {name="c", profile="third"}]\n',
        encoding="utf-8",
    )
    assert main(["chain", "--prompt=hello", "--config", str(config)]) == 3
    assert [(item["profile"], item["agent"], item["status"]) for item in records(log)] == [
        ("first", "claude", "success"),
        ("second", "claude", "error"),
    ]


@pytest.mark.usefixtures("no_process_spawn")
@pytest.mark.parametrize(
    ("arguments", "exit_code"),
    [
        (["cx", "prompt", "--dry-run"], 0),
        (["cx", "prompt", "--cwd", "missing"], 2),
        (["cx", "prompt", "--max-turns", "zero"], 2),
        (["unknown", "prompt"], 2),
        (["list"], 0),
        (["help"], 0),
        (["completion", "zsh"], 0),
        (["config", "validate"], 0),
    ],
)
def test_nothing_is_logged_when_no_agent_is_launched(
    tmp_path: Path, log: Path, arguments: list[str], exit_code: int
) -> None:
    config = write_agent(tmp_path, "codex", "")
    located = [*arguments, "--config", str(config)] if arguments[-1] not in {"zsh"} else arguments
    if arguments == ["help"]:
        located = arguments
    assert main(located) == exit_code
    assert not log.exists()


@pytest.mark.parametrize("value", [None, ""])
def test_an_unset_or_empty_variable_disables_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is not None:
        monkeypatch.setenv("PRATFALL_RUN_LOG", value)
    config = write_agent(tmp_path, "claude", CLAUDE_SUCCESS)
    before = set(tmp_path.iterdir())
    assert main(["cc", "prompt", "--config", str(config)]) == 0
    assert set(tmp_path.iterdir()) == before


@pytest.mark.parametrize(
    ("value", "location"),
    [("~/logs/deep/runs.jsonl", "home/logs/deep/runs.jsonl"), ("rel/runs.jsonl", "rel/runs.jsonl")],
)
def test_the_path_is_expanded_and_created_privately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str, location: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PRATFALL_RUN_LOG", value)
    (tmp_path / "elsewhere").mkdir()
    config = write_agent(tmp_path, "claude", CLAUDE_SUCCESS)
    assert main(["cc", "prompt", "--config", str(config), "--cwd", "elsewhere"]) == 0
    written = tmp_path / location
    assert len(records(written)) == 1
    assert stat.S_IMODE(written.stat().st_mode) == 0o600
    assert stat.S_IMODE(written.parent.stat().st_mode) == 0o700


def test_the_log_holds_no_payload_text(
    tmp_path: Path, log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOME_TOKEN", "SECRET-ENV")
    config = write_agent(tmp_path, "claude", CLAUDE_SESSION)
    assert (
        main(["cc", "SECRET-PROMPT", "--config", str(config), "--", "--debug-file=SECRET-ARG"]) == 0
    )
    failing = write_agent(
        tmp_path, "codex", "import sys\nprint('SECRET-ERROR', file=sys.stderr)\nsys.exit(3)\n"
    )
    assert main(["cx", "SECRET-PROMPT", "--config", str(failing)]) == 3
    assert len(records(log)) == 2
    assert "SECRET" not in log.read_text(encoding="utf-8")


def test_concurrent_writers_keep_their_lines_whole(tmp_path: Path) -> None:
    path = tmp_path / "runs.jsonl"
    script = (
        "import sys\nfrom pathlib import Path\nfrom pratfall.run_log import append_record\n"
        "for index in range(50):\n"
        "    append_record(Path(sys.argv[1]),"
        " {'writer': sys.argv[2], 'index': index, 'pad': sys.argv[2] * 20000}, lock_wait=30)\n"
    )

    def write(writer: str) -> int:
        return subprocess.run(
            [sys.executable, "-c", script, str(path), writer],
            env={"PYTHONPATH": SOURCE},
            timeout=60,
            check=False,
        ).returncode

    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(write, "abcdefgh")) == [0] * 8
    written = records(path)
    assert sorted((str(item["writer"]), item["index"]) for item in written) == [
        (writer, index) for writer in "abcdefgh" for index in range(50)
    ]
    assert all(item["pad"] == str(item["writer"]) * 20000 for item in written)


@pytest.mark.parametrize("json_mode", [False, True])
def test_an_unwritable_log_warns_once_and_leaves_the_run_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    json_mode: bool,
) -> None:
    config = write_agent(tmp_path, "claude", CLAUDE_SESSION)
    blocked = tmp_path / "file" / "runs.jsonl"
    blocked.parent.write_text("", encoding="utf-8")
    monkeypatch.setenv("PRATFALL_RUN_LOG", str(blocked))
    arguments = ["cc", "prompt", "--config", str(config), *(["--json"] if json_mode else [])]
    assert main(arguments) == 0
    captured = capfd.readouterr()
    answer = json.loads(captured.out)["output"] if json_mode else captured.out.rstrip("\n")
    assert answer == "SECRET-ANSWER"
    assert captured.err == f"prat: cannot write run log {blocked}: not a directory\n"


def test_an_unknown_home_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PRATFALL_RUN_LOG", "~no-such-user-here/runs.jsonl")
    config = write_agent(tmp_path, "claude", CLAUDE_SESSION)
    assert main(["cc", "prompt", "--config", str(config)]) == 0
    assert capfd.readouterr().err == (
        "prat: cannot write run log ~no-such-user-here/runs.jsonl: cannot expand '~'\n"
    )


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_a_broken_stream_does_not_break_logging_or_warning(
    tmp_path: Path, log: Path, stream: str
) -> None:
    config = write_agent(tmp_path, "claude", CLAUDE_SESSION)
    target = log if stream == "stdout" else tmp_path
    reader, writer = os.pipe()
    os.close(reader)
    try:
        completed = subprocess.run(
            [sys.executable, "-c", BOOTSTRAP, "cc", "prompt", "--config", str(config)],
            cwd=tmp_path,
            env=child_env(tmp_path, target),
            stdin=subprocess.DEVNULL,
            stdout=writer if stream == "stdout" else subprocess.PIPE,
            stderr=writer if stream == "stderr" else subprocess.PIPE,
            timeout=20,
            check=False,
        )
    finally:
        os.close(writer)
    if stream == "stdout":
        assert completed.returncode == 1
        assert completed.stderr == b""
        assert len(records(log)) == 1
    else:
        assert completed.returncode == 0
        assert completed.stdout == b"SECRET-ANSWER\n"


def sized_agent(tmp_path: Path, size: int) -> Path:
    return write_agent(
        tmp_path,
        "claude",
        "import json\n"
        'print(json.dumps({"type": "result", "subtype": "success", "is_error": False,'
        f' "result": "x" * {size}, "usage": {{"input_tokens": 1, "output_tokens": 1}}}}))\n',
    )


@pytest.mark.parametrize("size", [10, 5000, 20000])
@pytest.mark.parametrize("logged", [False, True])
def test_an_undeliverable_answer_exits_one_with_or_without_the_log(
    tmp_path: Path,
    log: Path,
    size: int,
    logged: bool,
) -> None:
    config = sized_agent(tmp_path, size)
    env = child_env(tmp_path, log)
    if not logged:
        del env["PRATFALL_RUN_LOG"]
    limit = 1000
    target = tmp_path / "answer"
    target.write_bytes(b"." * limit)
    with target.open("ab") as stdout:
        completed = subprocess.run(
            [sys.executable, "-B", "-c", BOOTSTRAP, "cc", "prompt", "--config", str(config)],
            cwd=tmp_path,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=subprocess.PIPE,
            timeout=20,
            check=False,
            preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit)),
        )
    assert completed.returncode == 1
    assert target.stat().st_size == limit
    if logged:
        assert len(records(log)) == 1


def test_a_held_lock_times_out_after_the_answer_was_delivered(tmp_path: Path, log: Path) -> None:
    config = write_agent(tmp_path, "claude", CLAUDE_SESSION)
    bootstrap = BOOTSTRAP.replace(
        "import sys\n",
        "import sys\nfrom pathlib import Path\nfrom pratfall import run_log\n"
        "wait = run_log._lock\n"
        "def lock(descriptor, _wait):\n"
        f"    while not Path({str(tmp_path / 'answered')!r}).exists(): pass\n"
        "    wait(descriptor, 0.05)\n"
        "run_log._lock = lock\n",
    )
    with log.open("a", encoding="utf-8") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        process = subprocess.Popen(
            [sys.executable, "-c", bootstrap, "cc", "prompt", "--config", str(config)],
            cwd=tmp_path,
            env=child_env(tmp_path, log),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            assert process.stdout is not None
            assert select.select([process.stdout], [], [], 10)[0], "the answer waited for the lock"
            assert os.read(process.stdout.fileno(), 100) == b"SECRET-ANSWER\n"
            (tmp_path / "answered").touch()
            _, stderr = process.communicate(timeout=10)
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate()
    assert process.returncode == 0
    assert stderr.decode() == (
        f"prat: cannot write run log {log}: timed out waiting for the file lock\n"
    )
    assert log.read_text(encoding="utf-8") == ""


def test_a_released_lock_lets_a_waiting_writer_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "runs.jsonl"
    with path.open("a", encoding="utf-8") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with pytest.raises(OSError, match="timed out waiting for the file lock"):
            append_record(path, {"line": 1}, lock_wait=0)
        monkeypatch.setattr(
            "pratfall.run_log.time.sleep", lambda _wait: fcntl.flock(holder, fcntl.LOCK_UN)
        )
        append_record(path, {"line": 2}, lock_wait=10)
    assert records(path) == [{"line": 2}]


def test_a_short_write_is_rolled_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "runs.jsonl"
    append_record(path, {"line": 1})
    write = os.write
    monkeypatch.setattr("pratfall.run_log.os.write", lambda fd, data: write(fd, data[:4]))
    with pytest.raises(OSError, match="incomplete write"):
        append_record(path, {"line": 2})
    assert records(path) == [{"line": 1}]


def test_a_fifo_without_a_reader_fails_at_once(tmp_path: Path) -> None:
    path = tmp_path / "pipe"
    os.mkfifo(path)
    with pytest.raises(OSError):
        append_record(path, {"line": 1})
