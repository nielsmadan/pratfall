import errno
import fcntl
import json
import os
import select
import shlex
import signal
import subprocess
import sys
import termios
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from pratfall import prompt_editor
from pratfall.errors import PratError
from pratfall.interruption import InterruptionState
from pratfall.local_trust import trust

_CONTROLLER = """
import fcntl, json, os, signal, sys, termios
from pathlib import Path
from pratfall.cli import main
from pratfall.prompt_editor import edit_prompt
from pratfall.prompt_input import InputInterrupted
from pratfall.errors import PratError
request = json.loads(Path(sys.argv[2]).read_text())
tty = os.open(sys.argv[1], os.O_RDWR)
fcntl.ioctl(tty, termios.TIOCSCTTY, 0)
attrs = termios.tcgetattr(tty)
foreground = os.tcgetpgrp(tty)
handlers = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGTTOU)}
report = {}
if request.get('immediate'):
    import subprocess
    original_spawn = subprocess.Popen
    def spawn(*args, **kwargs):
        process = original_spawn(*args, **kwargs)
        process.wait(timeout=3)
        return process
    subprocess.Popen = spawn
if request.get('lingering_group'):
    import pratfall.prompt_editor as editor_module
    editor_module._group_exists = lambda group: True
    editor_module.TERMINATE_GRACE = editor_module.FINAL_DRAIN_GRACE = 0
try:
    if 'args' in request:
        report['code'] = main(request['args'])
    else:
        try:
            report['value'] = edit_prompt(request.get('draft', 'draft').encode(), Path.cwd(), os.environ).decode()
            report['code'] = 0
        except InputInterrupted as error:
            report.update(code=128 + error.signum, error=str(error))
        except PratError as error:
            report.update(code=error.exit_code, error=str(error))
finally:
    report['foreground_restored'] = os.tcgetpgrp(tty) == foreground
    report['attributes_restored'] = termios.tcgetattr(tty) == attrs
    report['handlers_restored'] = all(signal.getsignal(s) == h for s,h in handlers.items())
    os.write(tty, b'RESTORED\\n')
    Path('report.json').write_text(json.dumps(report))
"""

_EDITOR_PREFIX = """
import fcntl, json, os, signal, stat, subprocess, sys, termios, time
from pathlib import Path
path = Path(sys.argv[-1])
_editor_tmp = Path('editor.json.tmp')
_editor_tmp.write_text(json.dumps(dict(
    argv=sys.argv[1:-1], draft=path.read_text(), path=str(path), cwd=os.getcwd(),
    tty=[os.isatty(fd) for fd in range(3)], foreground=os.tcgetpgrp(0) == os.getpgrp(),
    mode=stat.S_IMODE(path.stat().st_mode), parent_mode=stat.S_IMODE(path.parent.stat().st_mode),
    pid=os.getpid(), group=os.getpgrp(), session=os.getsid(0), parent_session=os.getsid(os.getppid())
)))
_editor_tmp.replace('editor.json')
"""


_JOB_SHELL = """
import fcntl, json, os, signal, sys, termios
from pathlib import Path
tty = os.open(sys.argv[1], os.O_RDWR)
fcntl.ioctl(tty, termios.TIOCSCTTY, 0)
signal.signal(signal.SIGTTOU, signal.SIG_IGN)
ready, go = os.pipe()
pid = os.fork()
if pid == 0:
    os.close(go)
    os.setpgid(0, 0)
    if os.read(ready, 1) != b'1':
        os._exit(0)
    os.close(ready)
    signal.signal(signal.SIGTTOU, signal.SIG_DFL)
    from pratfall.prompt_editor import edit_prompt
    report = {}
    try:
        report['value'] = edit_prompt(b'draft', Path.cwd(), os.environ).decode()
    except Exception as error:
        report['error'] = repr(error)
    report['foreground'] = os.tcgetpgrp(tty) == os.getpgrp()
    Path('report.json').write_text(json.dumps(report))
    os._exit(0)
os.close(ready)
os.setpgid(pid, pid)
_job_tmp = Path('job.json.tmp')
_job_tmp.write_text(json.dumps({'pid': pid, 'group': pid}))
_job_tmp.replace('job.json')
os.tcsetpgrp(tty, pid)
os.write(go, b'1')
os.close(go)
stops, holders = [], []
while True:
    _, status = os.waitpid(pid, os.WUNTRACED)
    if not os.WIFSTOPPED(status):
        break
    stops.append(os.WSTOPSIG(status))
    holders.append(os.tcgetpgrp(tty) == pid)
    os.tcsetpgrp(tty, pid)
    os.killpg(pid, signal.SIGCONT)
Path('shell.json').write_text(json.dumps({'stops': stops, 'holders': holders}))
"""


_KILLING_SHELL = (
    _JOB_SHELL.replace(
        """    holders.append(os.tcgetpgrp(tty) == pid)
    os.tcsetpgrp(tty, pid)
    os.killpg(pid, signal.SIGCONT)
""",
        """    stopped_foregrounds.append(os.tcgetpgrp(tty))
    if len(stops) > 1:
        os.killpg(pid, signal.SIGKILL)
        continue
    os.tcsetpgrp(tty, os.getpgrp())
    reclaimed = os.tcgetpgrp(tty)
    os.killpg(pid, signal.SIGTERM)
    os.killpg(pid, signal.SIGCONT)
""",
    )
    .replace("stops, holders = [], []", "stops, stopped_foregrounds, reclaimed = [], [], None")
    .replace(
        "report['foreground'] = os.tcgetpgrp(tty) == os.getpgrp()",
        "report.update(foreground_group=os.tcgetpgrp(tty), job_group=os.getpgrp())",
    )
    .replace(
        "{'stops': stops, 'holders': holders}",
        "{'stops': stops, 'stopped_foregrounds': stopped_foregrounds, "
        "'reclaimed': reclaimed, 'shell_group': os.getpgrp(), 'job_group': pid, "
        "'final_foreground': os.tcgetpgrp(tty)}",
    )
)


@dataclass
class EditorSession:
    process: subprocess.Popen[bytes]
    master: int
    directory: Path

    def wait_for(self, marker: bytes) -> bytes:
        output = bytearray()
        deadline = time.monotonic() + 8
        while marker not in output and time.monotonic() < deadline:
            ready, _, _ = select.select([self.master], [], [], 0.05)
            if ready:
                output.extend(os.read(self.master, 65536))
        assert marker in output, output
        return bytes(output)

    def finish(self) -> tuple[dict[str, Any], bytes, bytes]:
        self.wait_for(b"RESTORED")
        stdout, stderr = self.process.communicate(timeout=8)
        assert self.process.returncode == 0, stderr.decode()
        report = json.loads((self.directory / "report.json").read_text())
        assert report["foreground_restored"]
        assert report["attributes_restored"]
        assert report["handlers_restored"]
        assert list((self.directory / "temp").iterdir()) == []
        return report, stdout, stderr


def _recorded_group(path: Path) -> int | None:
    if not path.exists():
        return None
    try:
        group = json.loads(path.read_text()).get("group")
    except (OSError, json.JSONDecodeError, AttributeError):
        return None
    return group if isinstance(group, int) and group > 0 else None


def _kill_group(group: int) -> None:
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(group, signal.SIGKILL)


def _group_alive(group: int) -> bool:
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_groups_exit(groups: set[int], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    remaining = set(groups)
    while remaining and time.monotonic() < deadline:
        remaining = {group for group in remaining if _group_alive(group)}
        if remaining:
            for group in remaining:
                _kill_group(group)
            time.sleep(0.02)


@contextmanager
def editor_session(
    directory: Path,
    code: str,
    request: dict[str, object] | None = None,
    environment: dict[str, str] | None = None,
    controller: str = _CONTROLLER,
) -> Iterator[EditorSession]:
    script = directory / "fake editor.py"
    script.write_text(_EDITOR_PREFIX + code)
    request_path = directory / "request.json"
    request_path.write_text(json.dumps(request or {}))
    temporary = directory / "temp"
    temporary.mkdir()
    env = {
        **os.environ,
        "EDITOR": shlex.join([sys.executable, "./fake editor.py", "quoted argument", "$literal"]),
        "VISUAL": "",
        "TMPDIR": str(temporary),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        **(environment or {}),
    }
    master, slave = os.openpty()
    process = subprocess.Popen(
        [sys.executable, "-c", controller, os.ttyname(slave), str(request_path)],
        cwd=directory,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        yield EditorSession(process, master, directory)
    finally:
        with suppress(OSError):
            os.close(master)
        with suppress(OSError):
            os.close(slave)
        groups = {process.pid}
        for name in ("job.json", "editor.json"):
            group = _recorded_group(directory / name)
            if group is not None:
                groups.add(group)
        for group in groups:
            _kill_group(group)
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                with suppress(OSError):
                    stream.close()
        for name in ("job.json", "editor.json"):
            group = _recorded_group(directory / name)
            if group is not None and group not in groups:
                groups.add(group)
                _kill_group(group)
        _wait_groups_exit(groups)


def test_foreground_editor_reads_terminal_and_atomic_replacement_restores_tty(
    tmp_path: Path,
) -> None:
    code = """
os.write(1, b'EDITOR READY\\n')
answer = os.read(0, 100)
settings = termios.tcgetattr(0)
settings[3] &= ~termios.ECHO
termios.tcsetattr(0, termios.TCSANOW, settings)
replacement = path.with_suffix('.new')
replacement.write_bytes(answer)
replacement.replace(path)
os.write(2, b'EDITOR DIAGNOSTIC\\n')
"""
    with editor_session(tmp_path, code) as session:
        session.wait_for(b"EDITOR READY")
        os.write(session.master, "edited café\n".encode())
        report, stdout, stderr = session.finish()
    assert report["value"] == "edited café\n"
    assert stdout == stderr == b""
    record = json.loads((tmp_path / "editor.json").read_text())
    assert record["argv"] == ["quoted argument", "$literal"]
    assert record["draft"] == "draft"
    assert record["tty"] == [True, True, True]
    assert record["foreground"]
    assert record["session"] == record["parent_session"]
    assert record["mode"] == 0o600
    assert record["parent_mode"] == 0o700
    assert not Path(record["path"]).exists()


@pytest.mark.parametrize("operation", ["read", "attributes"])
def test_editor_owns_terminal_before_first_operation(tmp_path: Path, operation: str) -> None:
    code = (
        "os.write(1, b'READING\\n')\npath.write_bytes(os.read(0, 100))\n"
        if operation == "read"
        else "termios.tcsetattr(0, termios.TCSANOW, termios.tcgetattr(0))\npath.write_text('edited')"
    )
    with editor_session(tmp_path, code) as session:
        if operation == "read":
            session.wait_for(b"READING")
            os.write(session.master, b"edited\n")
        report, _, _ = session.finish()
    assert report["value"].strip() == "edited"
    record = json.loads((tmp_path / "editor.json").read_text())
    assert record["foreground"]


@pytest.mark.parametrize(
    ("visual", "editor", "expected"),
    [
        ("visual --flag", "other", ["visual", "--flag"]),
        (" \t", 'editor "a b"', ["editor", "a b"]),
        ("", " \n", ["vi"]),
    ],
)
def test_editor_environment_precedence(visual: str, editor: str, expected: list[str]) -> None:
    assert prompt_editor._editor_command({"VISUAL": visual, "EDITOR": editor}) == expected


def test_editor_defaults_to_vi_without_editor_variables() -> None:
    assert prompt_editor._editor_command({}) == ["vi"]


@pytest.mark.parametrize(
    ("command", "message"),
    [
        ('"', "cannot edit prompt: no closing quotation"),
        ("''", "editor command must contain a valid executable"),
    ],
)
def test_invalid_editor_command_is_normalized(tmp_path: Path, command: str, message: str) -> None:
    with pytest.raises(PratError) as caught:
        prompt_editor.edit_prompt(b"draft", tmp_path, {"VISUAL": command})
    assert (str(caught.value), caught.value.code) == (message, "invalid_arguments")


@pytest.mark.parametrize("command", ["''", '"" --wait', "vi\0", "vi 'a\0b'"])
def test_editor_command_needs_a_named_executable_without_nul(command: str) -> None:
    with pytest.raises(PratError) as caught:
        prompt_editor._editor_command({"VISUAL": command})
    assert (str(caught.value), caught.value.code) == (
        "editor command must contain a valid executable",
        "invalid_arguments",
    )


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("path.write_bytes(b'')", "empty"),
        ("path.write_bytes(b' \\n')", "whitespace"),
        ("path.write_bytes(b'\\xff')", "UTF-8"),
        ("path.write_bytes(b'a\\0b')", "NUL"),
        ("path.write_bytes(b'x' * (4194304 + 1))", "the limit is 4 MiB"),
        ("path.unlink()", "cannot open"),
        ("path.unlink(); path.mkdir()", "regular file"),
        ("sys.exit(7)", "status 7"),
    ],
)
def test_invalid_edit_cleans_up_and_restores_terminal(
    tmp_path: Path, code: str, message: str
) -> None:
    with editor_session(tmp_path, code) as session:
        report, _, _ = session.finish()
    assert report["code"] == 2
    assert message in report["error"]


def test_editor_launch_failure_restores_terminal(tmp_path: Path) -> None:
    with editor_session(tmp_path, "", environment={"VISUAL": "/nonexistent/editor"}) as session:
        report, _, _ = session.finish()
    assert report["code"] == 2
    assert report["error"] == "cannot edit prompt: /nonexistent/editor: no such file or directory"


@pytest.mark.parametrize(
    ("number", "message"),
    [
        (errno.ENXIO, "--edit: editing needs a terminal; no controlling terminal is available"),
        (errno.ENODEV, "--edit: editing needs a terminal; no controlling terminal is available"),
        (errno.ENOENT, "--edit: editing needs a terminal; no controlling terminal is available"),
        (errno.EACCES, "cannot edit prompt: /dev/tty: permission denied"),
    ],
)
def test_terminal_open_failure_names_the_missing_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, number: int, message: str
) -> None:
    real_open = os.open

    def no_terminal(path: str, flags: int, *rest: int, **options: Any) -> int:
        if path == "/dev/tty":
            raise OSError(number, os.strerror(number), path)
        return real_open(path, flags, *rest, **options)

    monkeypatch.setattr(os, "open", no_terminal)
    with pytest.raises(PratError) as caught:
        prompt_editor.edit_prompt(b"draft", tmp_path, {"VISUAL": "vi"}, flag="--edit")
    assert (str(caught.value), caught.value.code) == (message, "invalid_arguments")


@pytest.mark.parametrize("chosen", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize("target", ["parent", "editor"])
def test_editor_signal_normalization_and_terminal_restoration(
    tmp_path: Path, chosen: signal.Signals, target: str
) -> None:
    code = """
signal.signal(signal.SIGINT, signal.SIG_DFL)
settings = termios.tcgetattr(0)
settings[3] &= ~termios.ECHO
termios.tcsetattr(0, termios.TCSANOW, settings)
os.write(1, b'READY\\n')
while True: signal.pause()
"""
    with editor_session(tmp_path, code) as session:
        session.wait_for(b"READY")
        record = json.loads((tmp_path / "editor.json").read_text())
        os.kill(session.process.pid if target == "parent" else record["pid"], chosen)
        report, _, _ = session.finish()
    assert report["code"] == 128 + chosen


def test_terminal_ctrl_c_is_normalized(tmp_path: Path) -> None:
    code = "signal.signal(signal.SIGINT, signal.SIG_DFL)\nos.write(1, b'READY\\n')\nos.read(0, 10)"
    with editor_session(tmp_path, code) as session:
        session.wait_for(b"READY")
        os.write(session.master, b"\x03")
        report, _, _ = session.finish()
    assert report["code"] == 130


@pytest.mark.parametrize("repeat", [False, True])
def test_interruption_kills_stubborn_editor_and_descendant(tmp_path: Path, repeat: bool) -> None:
    code = """
signal.signal(signal.SIGINT, signal.SIG_IGN)
signal.signal(signal.SIGTERM, lambda *_: os.write(1, b'TERMINATING\\n'))
child_code = '''import fcntl, signal, sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open('descendant.lock', 'w') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    print('DESCENDANT READY', flush=True)
    while True: signal.pause()
'''
subprocess.Popen([sys.executable, '-c', child_code])
while True: signal.pause()
"""
    with editor_session(tmp_path, code) as session:
        session.wait_for(b"DESCENDANT READY")
        os.kill(session.process.pid, signal.SIGTERM)
        session.wait_for(b"TERMINATING")
        if repeat:
            os.kill(session.process.pid, signal.SIGINT)
        report, _, _ = session.finish()
        with (tmp_path / "descendant.lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        record = json.loads((tmp_path / "editor.json").read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(record["pid"], 0)
    assert report["code"] == 143


@pytest.mark.parametrize("code", [0, 9])
def test_editor_immediate_exit_restores_foreground(tmp_path: Path, code: int) -> None:
    with editor_session(tmp_path, f"sys.exit({code})", {"immediate": True}) as session:
        report, _, _ = session.finish()
    assert report["code"] == (2 if code else 0)
    if code:
        assert "status 9" in report["error"]
    else:
        assert report["value"] == "draft"


def test_editor_group_that_outlives_cleanup_fails_and_restores_terminal(tmp_path: Path) -> None:
    with editor_session(
        tmp_path, "path.write_text('edited')", {"lingering_group": True}
    ) as session:
        report, _, _ = session.finish()
    assert report == {
        "code": 2,
        "error": "could not clean up editor process group",
        "foreground_restored": True,
        "attributes_restored": True,
        "handlers_restored": True,
    }


def test_edited_prompt_accepts_exact_byte_limit(tmp_path: Path) -> None:
    with editor_session(tmp_path, "path.write_bytes(b'x' * 4194304)") as session:
        report, _, _ = session.finish()
    assert report["code"] == 0
    assert report["value"] == "x" * 4194304


def test_edit_cli_composes_draft_and_keeps_pipelines_separate(tmp_path: Path) -> None:
    agent = tmp_path / "agent.py"
    agent.write_text("""import json, os, sys
prompt = sys.stdin.buffer.read().decode()
answer = json.dumps(dict(prompt=prompt, cwd=os.getcwd()))
print(json.dumps(dict(type='thread.started', thread_id='fixture')))
print(json.dumps(dict(type='turn.started')))
print(json.dumps(dict(type='item.completed', item=dict(id='answer', type='agent_message', text=answer))))
print(json.dumps(dict(type='turn.completed', usage=dict(input_tokens=1, cached_input_tokens=0, output_tokens=2))))
""")
    (tmp_path / "project").mkdir()
    (tmp_path / "context.md").write_text("$input context\n")
    (tmp_path / ".pratfile").write_text(
        "version=1\n[agents.codex]\ncommand="
        + json.dumps([sys.executable, str(agent)])
        + '\n[templates.review]\nprompt="Review $input"\n'
    )
    trust(tmp_path, os.environ)
    code = """
os.write(1, b'EDITING\\n')
addition = os.read(0, 100)
path.write_bytes(path.read_bytes() + addition)
"""
    request: dict[str, object] = {
        "args": [
            "-e",
            "cx",
            "task",
            "-t",
            "review",
            "--context",
            "context.md",
            "--context",
            "-",
            "--cwd",
            "project",
            "--json",
            "--timeout",
            "1",
        ]
    }
    with editor_session(tmp_path, code, request) as session:
        assert session.process.stdin is not None
        session.process.stdin.write(b"pipeline input")
        session.process.stdin.close()
        session.process.stdin = None
        session.wait_for(b"EDITING")
        time.sleep(1.1)
        os.write(session.master, b" + edited\n")
        report, stdout, stderr = session.finish()
    draft = (
        '# Context: "context.md"\n\n$input context\n\n\n'
        "# Context: stdin\n\npipeline input\n\nReview task"
    )
    editor = json.loads((tmp_path / "editor.json").read_text())
    assert editor["draft"] == draft
    assert editor["cwd"] == str(tmp_path)
    assert report["code"] == 0, stderr
    result = json.loads(stdout)
    assert result["status"] == "success"
    assert json.loads(result["output"]) == {
        "prompt": draft + " + edited\n",
        "cwd": str(tmp_path / "project"),
    }


@pytest.mark.parametrize(
    "arguments", [[], ["--prompt="], ["--prompt= \n"], ["--template", "blank"]]
)
def test_edit_cli_allows_absent_or_blank_draft(tmp_path: Path, arguments: list[str]) -> None:
    agent = tmp_path / "agent.py"
    agent.write_text("import json; print(json.dumps({'response': 'answer'}))")
    (tmp_path / ".pratfile").write_text(
        "version=1\n[agents.gemini]\ncommand="
        + json.dumps([sys.executable, str(agent)])
        + '\n[templates.blank]\nprompt="$input"\n'
    )
    trust(tmp_path, os.environ)
    with editor_session(
        tmp_path,
        "path.write_text('final prompt')",
        {"args": ["gm", "--edit", "--json", *arguments]},
    ) as session:
        assert session.process.stdin is not None
        session.process.stdin.close()
        session.process.stdin = None
        report, stdout, _ = session.finish()
    assert report["code"] == 0
    assert json.loads(stdout)["output"] == "answer"
    assert json.loads((tmp_path / "editor.json").read_text())["draft"] == (
        " \n" if arguments == ["--prompt= \n"] else ""
    )


@pytest.mark.parametrize("chosen", [signal.SIGTTIN, signal.SIGTTOU])
def test_editor_resumes_terminal_stop_after_handoff(tmp_path: Path, chosen: signal.Signals) -> None:
    code = f"os.kill(os.getpid(), {int(chosen)})\npath.write_text('resumed')"
    with editor_session(tmp_path, code) as session:
        report, _, _ = session.finish()
    assert report["value"] == "resumed"


@pytest.mark.parametrize("chosen", [signal.SIGTSTP, signal.SIGSTOP])
def test_suspending_the_editor_suspends_prat_and_resumes_the_edit(
    tmp_path: Path, chosen: signal.Signals
) -> None:
    code = f"""
path.write_text('before')
os.kill(0, {int(chosen)})
path.write_text(f'resumed in foreground: {{os.tcgetpgrp(0) == os.getpgrp()}}')
"""
    with editor_session(tmp_path, code, controller=_JOB_SHELL) as session:
        _, stderr = session.process.communicate(timeout=15)
        assert session.process.returncode == 0, stderr.decode()
    report = json.loads((tmp_path / "report.json").read_text())
    assert report == {"value": "resumed in foreground: True", "foreground": True}
    shell = json.loads((tmp_path / "shell.json").read_text())
    assert shell == {"stops": [signal.SIGTSTP], "holders": [True]}
    assert list((tmp_path / "temp").iterdir()) == []


def test_killing_the_suspended_job_ends_prat_and_leaves_the_terminal_with_the_shell(
    tmp_path: Path,
) -> None:
    code = """
os.kill(0, signal.SIGTSTP)
path.write_text('continued')
"""
    with editor_session(tmp_path, code, controller=_KILLING_SHELL) as session:
        _, stderr = session.process.communicate(timeout=15)
        assert session.process.returncode == 0, stderr.decode()
    report_path = tmp_path / "report.json"
    report = json.loads(report_path.read_text()) if report_path.exists() else {}
    shell = json.loads((tmp_path / "shell.json").read_text())
    editor_path = tmp_path / "editor.json"
    editor = json.loads(editor_path.read_text()) if editor_path.exists() else {}
    evidence = json.dumps({"job": report, "shell": shell, "editor_group": editor.get("group")})
    assert report.get("error") == "InputInterrupted('interrupted by SIGTERM (signal 15)')", evidence
    assert report["foreground_group"] != report["job_group"], evidence
    assert shell["stops"] == [signal.SIGTSTP], evidence
    assert shell["reclaimed"] == shell["shell_group"], evidence
    assert shell["final_foreground"] == shell["shell_group"], evidence
    assert list((tmp_path / "temp").iterdir()) == []


def test_editor_session_teardown_kills_suspended_job_and_editor_groups(tmp_path: Path) -> None:
    suspending_shell = _JOB_SHELL.replace(
        """    os.tcsetpgrp(tty, pid)
    os.killpg(pid, signal.SIGCONT)
""",
        """    os.write(tty, b'JOB STOPPED\\n')
    while True:
        signal.pause()
""",
    )
    code = "os.kill(0, signal.SIGTSTP)\n"
    with (
        pytest.raises(RuntimeError, match="simulated failure"),
        editor_session(tmp_path, code, controller=suspending_shell) as session,
    ):
        session.wait_for(b"JOB STOPPED")
        raise RuntimeError("simulated failure")
    job = json.loads((tmp_path / "job.json").read_text())
    editor = json.loads((tmp_path / "editor.json").read_text())
    assert not _group_alive(job["group"])
    assert not _group_alive(editor["group"])


@pytest.mark.parametrize("status", [0, 7])
def test_editor_exit_cleans_up_descendants(tmp_path: Path, status: int) -> None:
    code = (
        """
child_code = '''import fcntl, signal, sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open('descendant.lock', 'w') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    print('ready', flush=True)
    while True: signal.pause()
'''
child = subprocess.Popen([sys.executable, '-c', child_code], stdout=subprocess.PIPE)
assert child.stdout.readline() == b'ready\\n'
"""
        + f"sys.exit({status})"
    )
    with editor_session(tmp_path, code) as session:
        report, _, _ = session.finish()
        with (tmp_path / "descendant.lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert report["code"] == (2 if status else 0)
    if status:
        assert "status 7" in report["error"]
    else:
        assert report["value"] == "draft"


@pytest.mark.parametrize(
    ("code", "detail", "received", "expected"),
    [
        (0, "", None, None),
        (-signal.SIGINT, "", None, int(signal.SIGINT)),
        (-signal.SIGTERM, "", None, int(signal.SIGTERM)),
        (-signal.SIGHUP, "", None, int(signal.SIGHUP)),
        (7, "boom", int(signal.SIGTERM), int(signal.SIGTERM)),
    ],
)
def test_editor_outcome_returns_signal_or_none(
    code: int, detail: str, received: int | None, expected: int | None
) -> None:
    assert prompt_editor._editor_outcome(code, detail, received) == expected


@pytest.mark.parametrize(
    ("code", "detail", "message"),
    [
        (127, "vi: no such file or directory", "cannot edit prompt: vi: no such file or directory"),
        (7, "", "editor exited with status 7"),
        (-signal.SIGKILL, "", f"editor exited with status {-signal.SIGKILL}"),
    ],
)
def test_editor_outcome_raises_on_error_or_nonzero_exit(
    code: int, detail: str, message: str
) -> None:
    with pytest.raises(PratError) as caught:
        prompt_editor._editor_outcome(code, detail, None)
    assert (str(caught.value), caught.value.code) == (message, "invalid_arguments")


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ((errno.ENOTTY, "Inappropriate ioctl for device"), "inappropriate ioctl for device"),
        (("Terminal attributes unavailable",), "terminal attributes unavailable"),
    ],
)
def test_termios_error_formats_reason_without_tuple_repr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    args: tuple[object, ...],
    expected: str,
) -> None:
    def fail_edit(*_args: object) -> None:
        raise termios.error(*args)

    monkeypatch.setattr(prompt_editor, "_edit", fail_edit)
    with pytest.raises(PratError) as caught:
        prompt_editor.edit_prompt(b"draft", tmp_path, {"VISUAL": "vi"})
    assert (str(caught.value), caught.value.code) == (
        f"cannot edit prompt: {expected}",
        "invalid_arguments",
    )


def test_wait_editor_returns_none_without_continuing_unresumed_editor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signals_sent: list[tuple[int, signal.Signals]] = []
    process = cast(subprocess.Popen[bytes], SimpleNamespace(pid=4321, returncode=None))
    terminal = prompt_editor._Terminal(3, 100, [])
    state = InterruptionState()

    monkeypatch.setattr(
        os, "waitpid", lambda _pid, _flags: (4321, (int(signal.SIGTSTP) << 8) | 0x7F)
    )
    monkeypatch.setattr(prompt_editor, "_suspend_with", lambda _pid, _term, _state: False)
    monkeypatch.setattr(
        prompt_editor, "_signal_group", lambda group, sig: signals_sent.append((group, sig))
    )

    assert prompt_editor._wait_editor(process, state, terminal) is None
    assert signals_sent == []


def test_cleanup_ignores_permission_error_from_exiting_editor_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[int, int]] = []
    process = cast(subprocess.Popen[bytes], SimpleNamespace(pid=4321, poll=lambda: 0))

    def fake_killpg(group: int, chosen: int) -> None:
        calls.append((group, chosen))
        if chosen != 0:
            raise PermissionError(errno.EPERM, "Operation not permitted")
        raise ProcessLookupError(errno.ESRCH, "No such process")

    monkeypatch.setattr(os, "killpg", fake_killpg)
    prompt_editor._cleanup(process, InterruptionState())
    assert calls == [
        (4321, signal.SIGTERM),
        (4321, signal.SIGCONT),
        (4321, 0),
    ]


def test_run_editor_skips_terminal_restore_after_release_even_if_cleanup_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restored: list[prompt_editor._Terminal] = []
    terminal = prompt_editor._Terminal(0, 100, [])
    state = InterruptionState()

    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *_args, **_kwargs: SimpleNamespace(pid=4321, returncode=None),
    )
    monkeypatch.setattr(prompt_editor, "_wait_editor", lambda *_args: None)

    def fail_cleanup(*_args: object) -> None:
        raise PratError("cleanup failed", code="invalid_arguments")

    monkeypatch.setattr(prompt_editor, "_cleanup", fail_cleanup)
    monkeypatch.setattr(prompt_editor, "_restore_terminal", restored.append)

    with pytest.raises(PratError, match="cleanup failed"):
        prompt_editor._run_editor(["vi"], tmp_path, terminal, state)
    assert restored == []
