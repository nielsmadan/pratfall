import json
import os
import shlex
import sys
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple, cast

from pratfall.cli.parsing import (
    _OPTION_SETTINGS,
    _RUN_VALUE_FLAGS,
    _TRI_STATE_FLAGS,
    _WORKFLOW_FLAGS,
    RunArguments,
    _run_cwd,
    _scan_run,
    option_flags,
)
from pratfall.cli.presentation import (
    PreviewParts,
    _emit_result,
    _emit_stdout,
    _escape_controls,
    _guard,
    _internal_message,
    _limit_text,
    _print_diagnostic,
    _status_lines,
    _stderr_is_tty,
    _StdoutLatch,
)
from pratfall.codes import (
    INTERNAL_ERROR,
    INTERRUPTED,
    INVALID_ARGUMENTS,
    SIGNAL_EXIT_BASE,
    exit_code_for,
)
from pratfall.config import merge_options, reject_blocked, resolve_profile
from pratfall.errors import PratError
from pratfall.limits import DEFAULT_MAX_PROMPT
from pratfall.models import Config, ResolvedProfile, Workflow, WorkflowStep
from pratfall.notify import encode, notification_for, send, should_notify
from pratfall.prompt_input import InputInterrupted, PromptLimit, PromptSource, acquire_prompt
from pratfall.prompt_templates import bind_input
from pratfall.workflow_plan import (
    _skipped_entry,
    early_result,
    input_problem,
    instance_arguments,
    instance_input,
    public_payload,
    step_arguments,
    step_input,
    step_parameters,
    workflow_parameters,
    workflow_prompts,
    workflow_result,
)
from pratfall.workflow_supervisor import PreparedWorkflow, supervise

LAUNCHER: tuple[str, ...] = (sys.executable, "-P", "-m", "pratfall", "__step")


class WorkflowSetup(NamedTuple):
    config: Config
    invocation_cwd: Path
    prepare_step: Callable[[tuple[str, ...], str | None, bool], PreviewParts]


def run_workflow(
    arguments: list[str],
    parsed: RunArguments,
    setup: WorkflowSetup,
    latch: _StdoutLatch,
    *,
    launcher: tuple[str, ...] = LAUNCHER,
) -> int:
    return _guard(
        lambda: _run_workflow(arguments, parsed, setup, latch, launcher),
        lambda error: _internal_failure(parsed, latch, error),
    )


def _run_workflow(
    arguments: list[str],
    parsed: RunArguments,
    setup: WorkflowSetup,
    latch: _StdoutLatch,
    launcher: tuple[str, ...],
) -> int:
    config, invocation_cwd = setup.config, setup.invocation_cwd
    name = parsed.selector
    try:
        prepared = _prepare(arguments, parsed, config, invocation_cwd)
        previews, problems = _prepared_steps(prepared, config, setup.prepare_step)
    except InputInterrupted as error:
        exit_code = SIGNAL_EXIT_BASE + error.signum
        payload = early_result(name, "interrupted", INTERRUPTED, exit_code, str(error))
        return _emit_early(payload, latch, json_mode=parsed.json)
    except PratError as error:
        payload = early_result(name, "error", error.code, error.exit_code, str(error))
        return _emit_early(payload, latch, json_mode=parsed.json)
    if problems:
        return _emit_cannot_start(name, prepared.workflow, problems, latch, json_mode=parsed.json)
    if parsed.dry_run:
        _emit_dry_run(prepared, previews, latch, json_mode=parsed.json)
        return 0
    started = time.monotonic()
    supervised = supervise(prepared, launcher, invocation_cwd)
    duration_ms = max(0, round((time.monotonic() - started) * 1000))
    payload = workflow_result(
        name,
        prepared.workflow,
        supervised.outcomes,
        duration_ms,
        supervised.interrupted_by,
        supervised.items,
    )
    _emit_workflow(payload, latch, json_mode=parsed.json)
    _guard(lambda: _notify(config, parsed, payload), lambda _: None)
    return cast(int, payload["exit_code"])


def _prepare(
    arguments: list[str], parsed: RunArguments, config: Config, invocation_cwd: Path
) -> PreparedWorkflow:
    name = parsed.selector
    workflow = config.workflows[name]
    _reject_flags(arguments, _help_command(name, parsed.config))
    prompts = workflow_prompts(config, workflow)
    names = workflow_parameters(workflow, prompts)
    label = f"workflow '{name}'"
    bound = bind_input(
        names,
        label,
        parsed.words,
        parsed.parameters,
        parsed.prompt_source,
        selector=name,
    )
    consumes = any(not step.after and step.input == "upstream" for step in workflow.steps)
    if not consumes and bound.source is not None:
        raise PratError(f"{label} takes no input", code=INVALID_ARGUMENTS)
    resolved = {
        step.name: _step_profile(config, name, step, parsed)
        for step in workflow.steps
        if step.selector not in config.blocked
    }
    timeouts = {
        step: _resolved_value(profile.options.timeout, "timeout")
        for step, profile in resolved.items()
    }
    limit = max(
        (
            _resolved_value(profile.options.max_prompt, "max_prompt")
            for profile in resolved.values()
        ),
        default=DEFAULT_MAX_PROMPT,
    )
    _run_cwd(parsed.cwd, invocation_cwd)
    base = _base_input(bound.source, invocation_cwd, limit) if consumes else None
    return PreparedWorkflow(
        name,
        workflow,
        prompts,
        bound.parameters,
        timeouts,
        base,
        _passthrough(parsed),
        config.local_digest,
        status_lines=_status_lines(progress=parsed.progress),
        prompt_limit=limit,
    )


_PROFILE_KEYS: Mapping[str, str] = MappingProxyType(
    {
        **{flag: key for flag, key in _RUN_VALUE_FLAGS.items() if key in _OPTION_SETTINGS},
        **{flag: key for flag, (key, _) in _TRI_STATE_FLAGS.items()},
        "-t": "prompt",
        "--template": "prompt",
        "--": "native_args",
    }
)


def _reject_flags(arguments: list[str], help_command: str) -> None:
    scan = _scan_run(arguments)
    flags = (
        token.name
        for token in scan.tokens
        if token.argument.startswith("-") and token.argument != "-"
    )
    rejected = next((flag for flag in flags if flag not in _WORKFLOW_FLAGS), None)
    if rejected is None and scan.native_arguments is not None:
        rejected = "--"
    if rejected is not None:
        raise PratError(_rejection(rejected, help_command), code=INVALID_ARGUMENTS)


def _help_command(name: str, config: str | None) -> str:
    return shlex.join(["prat", "help", name, *(["--config", config] if config else [])])


def _rejection(flag: str, help_command: str) -> str:
    refused = f"{flag} is not supported for workflows"
    if flag == "--context":
        return f"{refused}; pass the material as the workflow's input with -f"
    if flag in {"-e", "--edit"}:
        return f"{refused}; write the input to a file and pass it with -f"
    key = _PROFILE_KEYS.get(flag)
    if key is None:
        return refused
    return f"{refused}; set {key} in the step profiles ({help_command} lists them)"


def _step_profile(
    config: Config, name: str, step: WorkflowStep, parsed: RunArguments
) -> ResolvedProfile:
    try:
        return resolve_profile(
            config, step.selector, parsed.options, option_flags(parsed.options), check=False
        )
    except PratError as error:
        raise PratError(
            f"workflow '{name}' step '{step.name}': {error}", code=error.code
        ) from error


def _resolved_value[T](value: T | None, key: str) -> T:
    if value is None:
        raise PratError(f"resolved {key} is missing", code=INVALID_ARGUMENTS)
    return value


def _base_input(source: PromptSource | None, invocation_cwd: Path, limit: int) -> str | None:
    prompt = acquire_prompt(
        source, invocation_cwd, sys.stdin, allow_absent=True, limit=PromptLimit(limit)
    )
    return prompt.decode("utf-8") or None


def _passthrough(parsed: RunArguments) -> tuple[str, ...]:
    timeout = parsed.options.timeout
    values = (
        ("--config", parsed.config),
        ("--cwd", parsed.cwd),
        ("--timeout", None if timeout is None else repr(timeout)),
    )
    switches = (("--progress", parsed.progress), ("--trace", parsed.trace))
    return (
        *(f"{flag}={value}" for flag, value in values if value is not None),
        *(flag for flag, enabled in switches if enabled),
    )


def _emit_early(payload: dict[str, object], latch: _StdoutLatch, *, json_mode: bool) -> int:
    if json_mode:
        _emit_stdout(json.dumps(payload, ensure_ascii=False), latch)
    else:
        _print_diagnostic(cast(dict[str, str], payload["error"])["message"])
    return cast(int, payload["exit_code"])


def _prepared_steps(
    prepared: PreparedWorkflow,
    config: Config,
    prepare_step: Callable[[tuple[str, ...], str | None, bool], PreviewParts],
) -> tuple[dict[str, PreviewParts], list[tuple[WorkflowStep, PratError]]]:
    previews: dict[str, PreviewParts] = {}
    problems: list[tuple[WorkflowStep, PratError]] = []
    for step in prepared.workflow.steps:
        try:
            reject_blocked(config, step.selector)
            previews[step.name] = _prepare_step(prepared, step, prepare_step)
        except PratError as error:
            problems.append((step, error))
    return previews, problems


def _prepare_step(
    prepared: PreparedWorkflow,
    step: WorkflowStep,
    prepare_step: Callable[[tuple[str, ...], str | None, bool], PreviewParts],
) -> PreviewParts:
    outputs = {entry.name: f"<output of {entry.name}>" for entry in prepared.workflow.steps}
    prompt = prepared.prompts[step.selector]
    item = None if step.each is None else f"<item of {step.each}>"
    if item is None:
        text = step_input(step, outputs, prepared.base)
        arguments = step_arguments(step, prompt, prepared.values, outputs, prepared.passthrough)
    else:
        text = instance_input(step, item, outputs, prepared.base)
        arguments = instance_arguments(
            step, prompt, item, prepared.values, outputs, prepared.passthrough
        )
    problem = input_problem(step, prompt, text, outputs, item, limit=prepared.prompt_limit)
    if problem is not None:
        raise PratError(problem, code=INVALID_ARGUMENTS)
    marked = item is not None or bool(step.bind) or (step.input == "upstream" and bool(step.after))
    return prepare_step(arguments, text, not marked)


def _emit_cannot_start(
    name: str,
    workflow: Workflow,
    problems: list[tuple[WorkflowStep, PratError]],
    latch: _StdoutLatch,
    *,
    json_mode: bool,
) -> int:
    step, first = problems[0]
    if json_mode:
        payload = early_result(
            name, "error", first.code, first.exit_code, f"step '{step.name}': {first}"
        )
        records = [
            {"step": failing.name, "code": problem.code, "message": str(problem)}
            for failing, problem in problems
        ]
        steps = [_skipped_entry(entry) for entry in workflow.steps]
        _emit_stdout(
            json.dumps(payload | {"steps": steps, "problems": records}, ensure_ascii=False), latch
        )
    else:
        for failing, problem in problems:
            _print_diagnostic(f"workflow '{name}' cannot start: step '{failing.name}': {problem}")
    return first.exit_code


def _internal_failure(parsed: RunArguments, latch: _StdoutLatch, error: Exception) -> int:
    message = _internal_message(error)
    exit_code = exit_code_for(INTERNAL_ERROR)
    payload = early_result(parsed.selector, "error", INTERNAL_ERROR, exit_code, message)
    with suppress(OSError, ValueError):
        if parsed.json and not latch.emitted:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            _print_diagnostic(message)
    return exit_code


def _step_parameters(prepared: PreparedWorkflow, step: WorkflowStep) -> dict[str, str]:
    return step_parameters(step, prepared.prompts[step.selector], prepared.values)


def _emit_dry_run(
    prepared: PreparedWorkflow,
    previews: Mapping[str, PreviewParts],
    latch: _StdoutLatch,
    *,
    json_mode: bool,
) -> None:
    if json_mode:
        _emit_stdout(json.dumps(_dry_run_payload(prepared, previews), ensure_ascii=False), latch)
        return
    blocks = (
        _dry_run_block(_dry_run_line(prepared, step), previews[step.name])
        for step in prepared.workflow.steps
    )
    _emit_stdout("\n\n".join(blocks), latch)


def _dry_run_block(line: str, preview: PreviewParts) -> str:
    stdin = [_indented("prompt:", 2), _indented(preview.stdin, 4)] if preview.stdin else []
    return "\n".join([line, *(_indented(text, 2) for text in preview.lines), *stdin])


def _indented(text: str, width: int) -> str:
    return "\n".join(" " * width + line if line else "" for line in text.split("\n"))


def _dry_run_payload(
    prepared: PreparedWorkflow, previews: Mapping[str, PreviewParts]
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "workflow": prepared.name,
        "dry_run": True,
        "parameters": dict(prepared.values),
        "steps": [
            {
                "step": step.name,
                "profile": step.selector,
                "after": list(step.after),
                "input": step.input,
                "bind": dict(step.bind),
                "each": step.each,
                "split": None if step.each is None else step.split,
                "as": step.as_parameter,
                "max_parallel": None if step.each is None else step.max_parallel,
                "max_items": None if step.each is None else step.max_items,
                "overflow": None if step.each is None else step.overflow,
                "parameters": _step_parameters(prepared, step),
                "invocation": previews[step.name].payload,
            }
            for step in prepared.workflow.steps
        ],
    }


def _dry_run_line(prepared: PreparedWorkflow, step: WorkflowStep) -> str:
    line = (
        f"{step.name}: profile={step.selector} after={','.join(step.after) or 'none'} "
        f"input={step.input}"
    )
    if step.bind:
        line += " bind=" + ",".join(f"{key}:{source}" for key, source in step.bind.items())
    line += _each_text(step)
    parameters = _step_parameters(prepared, step)
    if parameters:
        line += " parameters=" + ",".join(
            f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in parameters.items()
        )
    return line


def _each_text(step: WorkflowStep) -> str:
    if step.each is None:
        return ""
    text = f" each={step.each} split={step.split}"
    text += "" if step.as_parameter is None else f" as={step.as_parameter}"
    text += f" max_parallel={step.max_parallel}"
    return text + _limit_text(step)


def _emit_workflow(payload: dict[str, object], latch: _StdoutLatch, *, json_mode: bool) -> None:
    _emit_result(dict(public_payload(payload)), latch, json_mode=json_mode)
    if json_mode or payload["status"] == "success":
        return
    print(_escape_controls(_failure_line(payload)), file=sys.stderr)


def _failure_line(payload: Mapping[str, object]) -> str:
    name = payload["workflow"]
    error = cast(Mapping[str, str], payload["error"])
    message = error.get("summary", error["message"])
    if payload["status"] == "interrupted":
        return f"prat: workflow '{name}': {message}"
    return f"prat: workflow '{name}' failed at {message}"


def _notify(config: Config, parsed: RunArguments, payload: Mapping[str, object]) -> None:
    options = merge_options(config.defaults, parsed.options)
    status = cast(str, payload["status"])
    duration_ms = cast(int, payload["duration_ms"])
    if not should_notify(options, status, duration_ms, stderr_is_tty=_stderr_is_tty()):
        return
    notification = notification_for(f"workflow {parsed.selector}", status, duration_ms)
    send(encode(notification, options.notify_method or "auto", os.environ))
