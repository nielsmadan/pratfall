from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import NamedTuple

from pratfall.catalog import AGENTS
from pratfall.cli.presentation import (
    Which,
    _emit,
    _error_payload,
    _escape_controls,
    _print_diagnostic,
    _problem_records,
    _problems_error,
    _StdoutLatch,
    render_table,
)
from pratfall.codes import INTERRUPTED, SIGNAL_EXIT_BASE, interrupted_by, signal_cause
from pratfall.config import UntrustedConfigError, agent_command, agent_executable
from pratfall.errors import PratError
from pratfall.interruption import InterruptionState, handler_for, handling
from pratfall.models import AgentSpec, Config, Invocation, ResultError
from pratfall.runner import ProcessResult, RunLimits, raw_stdout, run

VERSION_TIMEOUT = 3.0
RUN_VERSION_TIMEOUT = 15.0
VERSION_OUTPUT_LIMIT = 64 * 1024
VERSION_LIMITS = RunLimits(stdout=VERSION_OUTPUT_LIMIT, stderr=VERSION_OUTPUT_LIMIT)


@dataclass(frozen=True)
class AgentCheck:
    agent: str
    executable: str
    path: str | None
    installed: bool
    version: str | None = None
    version_error: str | None = None


class VersionProbe(NamedTuple):
    process: ProcessResult
    version: str | None
    error: str | None


@dataclass
class _DoctorState(InterruptionState):
    result_chosen: bool = False


class _DoctorInterrupted(Exception):
    pass


@dataclass(frozen=True, kw_only=True)
class ConfigCheck:
    config: Config
    files: tuple[dict[str, object], ...]
    file_lines: tuple[str, ...]
    problems: tuple[PratError, ...]
    notes: tuple[str, ...]


def _doctor_inventory(
    config: Config, which: Which, interruption: InterruptionState | None = None
) -> list[AgentCheck]:
    records: list[AgentCheck] = []
    for agent in AGENTS:
        if interruption is not None and interruption.received is not None:
            break
        executable = agent_executable(config, agent)
        found = which(executable)
        records.append(AgentCheck(agent.name, executable, found, found is not None))
    return records


@contextmanager
def _track_interruption(state: _DoctorState) -> Iterator[None]:
    raise_immediately = True

    def on_first(_signum: int) -> None:
        if raise_immediately and not state.result_chosen:
            raise _DoctorInterrupted

    with handling(handler_for(state, on_first=on_first)):
        try:
            yield
        finally:
            raise_immediately = False


def _doctor_report(
    checked: ConfigCheck,
    *,
    json_mode: bool,
    versions: bool,
    cwd: Path,
    which: Which,
    version_timeout: float | None = None,
) -> tuple[dict[str, object], list[str], int, str | None]:
    if not json_mode:
        for note in checked.notes:
            _print_diagnostic(f"note: {note}", "plain")
    config = checked.config
    if not versions:
        records = _doctor_inventory(config, which)
        return _doctor_result(checked, records, versions=False)

    timeout = VERSION_TIMEOUT if version_timeout is None else version_timeout
    records = []
    interruption = _DoctorState()

    def choose() -> tuple[dict[str, object], list[str], int, str | None]:
        result = _doctor_result(checked, records, versions=True, interrupted=interruption.received)
        interruption.result_chosen = True
        return result

    try:
        with _track_interruption(interruption):
            try:
                records = _doctor_inventory(config, which, interruption)
                for index, (agent, record) in enumerate(zip(AGENTS, records, strict=False)):
                    if interruption.received is not None:
                        break
                    if not record.installed:
                        continue
                    probe = probe_version(agent_command(config, agent), agent, cwd, timeout)
                    records[index] = replace(
                        record, version=probe.version, version_error=probe.error
                    )
                    if probe.process.interrupted_by is not None:
                        interruption.received = probe.process.interrupted_by
                prepared = choose()
            except _DoctorInterrupted:
                prepared = choose()
    except _DoctorInterrupted:
        prepared = choose()
    return prepared


def _emit_doctor(
    prepared: tuple[dict[str, object], list[str], int, str | None],
    *,
    json_mode: bool,
    latch: _StdoutLatch | None = None,
) -> int:
    payload, lines, exit_code, message = prepared
    _emit(payload, lines, json_mode=json_mode, latch=latch)
    if message is not None and not json_mode:
        _print_diagnostic(message)
    return exit_code


def _doctor(
    checked: ConfigCheck,
    *,
    json_mode: bool,
    versions: bool,
    cwd: Path,
    which: Which,
    version_timeout: float | None = None,
) -> int:
    prepared = _doctor_report(
        checked,
        json_mode=json_mode,
        versions=versions,
        cwd=cwd,
        which=which,
        version_timeout=version_timeout,
    )
    return _emit_doctor(prepared, json_mode=json_mode)


def _doctor_result(
    checked: ConfigCheck,
    records: Sequence[AgentCheck],
    *,
    versions: bool,
    interrupted: int | None = None,
) -> tuple[dict[str, object], list[str], int, str | None]:
    missing_agents = interrupted is None and not any(record.installed for record in records)
    problems = (
        *checked.problems,
        *(
            (PratError("no agent is installed", code="executable_not_found"),)
            if missing_agents
            else ()
        ),
    )
    verdict = (
        "check interrupted"
        if interrupted is not None
        else f"{len(problems)} problem{'s' if len(problems) > 1 else ''} found"
        if problems
        else "no problems found"
    )
    config_lines = [
        *checked.file_lines,
        *(
            str(problem)
            for problem in checked.problems
            if not isinstance(problem, UntrustedConfigError)
        ),
    ]
    agent_lines = _agent_lines(records, versions=versions, complete=len(records) == len(AGENTS))
    lines = [
        "Config",
        *map(_escape_controls, config_lines),
        "",
        *([*agent_lines, ""] if agent_lines else []),
        verdict,
    ]
    payload: dict[str, object] = {
        "agents": [asdict(record) for record in records],
        "files": list(checked.files),
        "problems": _problem_records(problems),
        "notes": list(checked.notes),
    }
    if interrupted is not None:
        message = interrupted_by(interrupted)
        interrupted_payload: dict[str, object] = {
            "status": "interrupted",
            "exit_code": SIGNAL_EXIT_BASE + interrupted,
            "error": {"code": "interrupted", "message": message},
        }
        return {**interrupted_payload, **payload}, lines, SIGNAL_EXIT_BASE + interrupted, message
    if problems:
        error = _problems_error(problems)
        return {**_error_payload(error), **payload}, lines, error.exit_code, None
    return payload, lines, 0, None


def _agent_lines(records: Sequence[AgentCheck], *, versions: bool, complete: bool) -> list[str]:
    installed = [record for record in records if record.installed]
    header = ("NAME", "PATH", *(("VERSION",) if versions else ()))
    rows = [
        (
            record.agent,
            record.path or "",
            *((record.version or record.version_error or "",) if versions else ()),
        )
        for record in installed
    ]
    missing = [_missing_name(record) for record in records if not record.installed]
    heading = f"Agents: {len(installed)} installed" if installed else "Agents: none installed"
    return [
        *([heading] if installed or complete else []),
        *(render_table([header, *rows]) if rows else []),
        *([f"not installed: {', '.join(missing)}"] if missing else []),
    ]


def _missing_name(record: AgentCheck) -> str:
    if record.executable == record.agent:
        return record.agent
    return f"{record.agent} ({_escape_controls(record.executable)})"


def probe_version(
    command: tuple[str, ...],
    agent: AgentSpec,
    cwd: Path,
    timeout: float,
    env: tuple[tuple[str, str], ...] = (),
) -> VersionProbe:
    invocation = Invocation((*command, *agent.version_args), b"", env)
    process = run(invocation, cwd, timeout, limits=VERSION_LIMITS)
    version, error = _version_result(process)
    return VersionProbe(process, version, error)


def _version_result(process: ProcessResult) -> tuple[str | None, str | None]:
    if process.error is not None:
        return None, _probe_failure(process.error)
    if process.native_exit_code is not None and process.native_exit_code < 0:
        return None, f"version probe died from {signal_cause(-process.native_exit_code)}"
    if process.native_exit_code != 0:
        return None, f"version probe exited with status {process.native_exit_code}"
    try:
        stdout = raw_stdout(process.capture).decode("utf-8").strip()
    except UnicodeDecodeError:
        return None, "version output is not valid UTF-8"
    if stdout:
        return stdout, None
    try:
        stderr = process.stderr.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None, "version output is not valid UTF-8"
    if stderr:
        return stderr, None
    return None, "version probe returned no version text"


def _probe_failure(error: ResultError) -> str:
    message = error.message
    if error.code == INTERRUPTED:
        return message
    rest = message.removeprefix("agent ")
    return f"version probe {rest}" if rest != message else f"version probe: {message}"
