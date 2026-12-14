from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from pratfall.catalog import AGENTS
from pratfall.cli.presentation import (
    _emit,
    _error_payload,
    _escape_controls,
    _print_diagnostic,
    _problem_records,
    _problems_error,
    render_table,
)
from pratfall.codes import INTERRUPTED, SIGNAL_EXIT_BASE, interrupted_by, signal_cause
from pratfall.config import UntrustedConfigError, agent_command
from pratfall.errors import PratError
from pratfall.interruption import InterruptionState, handler_for, handling
from pratfall.models import AgentSpec, Config, Invocation, ResultError
from pratfall.runner import ProcessResult, RunLimits, raw_stdout, run

VERSION_TIMEOUT = 3.0
RUN_VERSION_TIMEOUT = 15.0
VERSION_OUTPUT_LIMIT = 64 * 1024
VERSION_LIMITS = RunLimits(stdout=VERSION_OUTPUT_LIMIT, stderr=VERSION_OUTPUT_LIMIT)

Which = Callable[[str], str | None]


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


def agent_executable(config: Config, agent: AgentSpec) -> str:
    return config.commands.get(agent.name, agent.command)[0]


def _doctor_inventory(
    config: Config, which: Which, interruption: InterruptionState | None = None
) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for agent in AGENTS:
        if interruption is not None and interruption.received is not None:
            break
        executable = agent_executable(config, agent)
        found = which(executable)
        records.append(
            {
                "agent": agent.name,
                "executable": executable,
                "path": found,
                "installed": found is not None,
                "version": None,
                "version_error": None,
            }
        )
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


def _doctor(
    checked: ConfigCheck,
    json_mode: bool,
    *,
    versions: bool,
    cwd: Path,
    which: Which,
    version_timeout: float = VERSION_TIMEOUT,
) -> int:
    if not json_mode:
        for note in checked.notes:
            _print_diagnostic(f"note: {note}", "plain")
    config = checked.config
    records: list[dict[str, object]] = []
    if not versions:
        records = _doctor_inventory(config, which)
        payload, lines, exit_code, _ = _doctor_result(checked, records, versions=False)
        _emit(payload, lines, json_mode=json_mode)
        return exit_code

    interruption = _DoctorState()
    try:
        with _track_interruption(interruption):
            try:
                records = _doctor_inventory(config, which, interruption)
                for agent, record in zip(AGENTS, records, strict=True):
                    if interruption.received is not None:
                        break
                    if not record["installed"]:
                        continue
                    process, version, version_error = probe_version(
                        agent_command(config, agent), agent, cwd, version_timeout
                    )
                    record["version"] = version
                    record["version_error"] = version_error
                    if process.interrupted_by is not None:
                        interruption.received = process.interrupted_by
                prepared = _doctor_result(
                    checked, records, versions=True, interrupted=interruption.received
                )
                interruption.result_chosen = True
            except _DoctorInterrupted:
                prepared = _doctor_result(
                    checked, records, versions=True, interrupted=interruption.received
                )
                interruption.result_chosen = True
    except _DoctorInterrupted:
        prepared = _doctor_result(
            checked, records, versions=True, interrupted=interruption.received
        )
        interruption.result_chosen = True

    payload, lines, exit_code, message = prepared
    _emit(payload, lines, json_mode=json_mode)
    if message is not None and not json_mode:
        _print_diagnostic(message)
    return exit_code


def _doctor_result(
    checked: ConfigCheck,
    records: list[dict[str, object]],
    *,
    versions: bool,
    interrupted: int | None = None,
) -> tuple[dict[str, object], list[str], int, str | None]:
    missing_agents = interrupted is None and not any(record["installed"] for record in records)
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
        "agents": records,
        "files": list(checked.files),
        "problems": _problem_records(problems),
        "notes": list(checked.notes),
    }
    if interrupted is not None:
        message = interrupted_by(interrupted)
        payload.update(
            status="interrupted",
            exit_code=SIGNAL_EXIT_BASE + interrupted,
            error={"code": "interrupted", "message": message},
        )
        return payload, lines, SIGNAL_EXIT_BASE + interrupted, message
    if problems:
        error = _problems_error(problems)
        return {**_error_payload(error), **payload}, lines, error.exit_code, None
    return payload, lines, 0, None


def _agent_lines(records: list[dict[str, object]], *, versions: bool, complete: bool) -> list[str]:
    installed = [record for record in records if record["installed"]]
    header = ("NAME", "PATH", *(("VERSION",) if versions else ()))
    rows = [
        (
            str(record["agent"]),
            str(record["path"]),
            *((str(record["version"] or record["version_error"] or ""),) if versions else ()),
        )
        for record in installed
    ]
    missing = [_missing_name(record) for record in records if not record["installed"]]
    heading = f"Agents: {len(installed)} installed" if installed else "Agents: none installed"
    return [
        *([heading] if installed or complete else []),
        *(render_table([header, *rows]) if rows else []),
        *([f"not installed: {', '.join(missing)}"] if missing else []),
    ]


def _missing_name(record: dict[str, object]) -> str:
    name = str(record["agent"])
    executable = str(record["executable"])
    return name if executable == name else f"{name} ({_escape_controls(executable)})"


def probe_version(
    command: tuple[str, ...],
    agent: AgentSpec,
    cwd: Path,
    timeout: float,
    env: tuple[tuple[str, str], ...] = (),
) -> tuple[ProcessResult, str | None, str | None]:
    invocation = Invocation((*command, *agent.version_args), b"", env)
    process = run(invocation, cwd, timeout, limits=VERSION_LIMITS)
    version, error = _version_result(process)
    return process, version, error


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
