import json
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, fields, replace
from typing import Any, NamedTuple, assert_never

from pratfall.codes import (
    INTERNAL_ERROR,
    INTERRUPTED,
    INVALID_ARGUMENTS,
    SIGNAL_EXIT_BASE,
    STDOUT_LIMIT_EXCEEDED,
    Code,
    exit_code_for,
)
from pratfall.codes import interrupted_by as interrupted_message
from pratfall.errors import PratError
from pratfall.fences import extract_code
from pratfall.limits import WORKFLOW_RESULT_BYTES
from pratfall.models import (
    SCHEMA_VERSION,
    Config,
    JsonValue,
    ResultError,
    Usage,
    Workflow,
    WorkflowStep,
)
from pratfall.prompt_templates import template_parameters

_USAGE_FIELDS = tuple(field.name for field in fields(Usage))
_LABEL_CHARACTERS = 80
_INDEX_LABEL = re.compile(r"#[0-9]+")
_BIDI_CONTROLS = frozenset(map(chr, (*range(0x202A, 0x202F), *range(0x2066, 0x206A))))


_CORE_RESULT_KEYS = frozenset(
    {
        "status",
        "exit_code",
        "output",
        "duration_ms",
        "usage",
        "cost_usd",
        "error",
        "structured_output",
    }
)


@dataclass(frozen=True)
class StepResult:
    status: str
    exit_code: int
    output: str
    duration_ms: int | None
    usage: Mapping[str, int | None] | None
    cost_usd: int | float | None
    error: ResultError | None
    structured_output: JsonValue = None
    has_structured_output: bool = False
    error_extra: Mapping[str, object] = field(default_factory=dict)
    extra: Mapping[str, object] = field(default_factory=dict)

    @property
    def payload(self) -> dict[str, object]:
        return _step_payload(self)


@dataclass(frozen=True)
class StepOutcome:
    step: str
    result: StepResult
    index: int | None = None


@dataclass(frozen=True)
class WorkflowResult:
    payload: dict[str, object]
    summary: str | None
    status: str
    exit_code: int
    duration_ms: int


class ParsedStepSpec(NamedTuple):
    arguments: tuple[str, ...]
    text: str | None
    config_digest: str | None
    status_lines: bool
    parent: int


def step_spec(
    arguments: Sequence[str],
    text: str | None,
    *,
    parent: int,
    config_digest: str | None,
    status_lines: bool,
) -> dict[str, object]:
    return {
        "version": 1,
        "parent": parent,
        "arguments": list(arguments),
        "input": text,
        "config_digest": config_digest,
        "status_lines": status_lines,
    }


def parse_step_spec(raw: object) -> ParsedStepSpec:
    if not isinstance(raw, dict):
        raise PratError("workflow step spec must be a JSON object", code=INVALID_ARGUMENTS)
    version = raw.get("version")
    if type(version) is not int or version != 1:
        raise PratError("workflow step spec version must be 1", code=INVALID_ARGUMENTS)
    arguments = raw.get("arguments")
    if not isinstance(arguments, list) or not all(isinstance(item, str) for item in arguments):
        raise PratError(
            "workflow step spec arguments must be a list of strings", code=INVALID_ARGUMENTS
        )
    parent = raw.get("parent")
    if type(parent) is not int:
        raise PratError("workflow step spec parent must be an integer", code=INVALID_ARGUMENTS)
    if "input" not in raw:
        raise PratError("workflow step spec must include input", code=INVALID_ARGUMENTS)
    text = raw["input"]
    if text is not None and not isinstance(text, str):
        raise PratError("workflow step spec input must be a string or null", code=INVALID_ARGUMENTS)
    digest = raw.get("config_digest")
    if digest is not None and not isinstance(digest, str):
        raise PratError(
            "workflow step spec config_digest must be a string or null", code=INVALID_ARGUMENTS
        )
    status_lines = raw.get("status_lines", False)
    if not isinstance(status_lines, bool):
        raise PratError("workflow step spec status_lines must be a boolean", code=INVALID_ARGUMENTS)
    return ParsedStepSpec(tuple(arguments), text, digest, status_lines, parent)


_TRAILING_RESULT_KEYS = frozenset({"items", "dropped"})


def _step_payload(result: StepResult) -> dict[str, object]:
    error = result.error
    payload: dict[str, object] = {
        key: value for key, value in result.extra.items() if key not in _TRAILING_RESULT_KEYS
    }
    payload["status"] = result.status
    payload["exit_code"] = result.exit_code
    payload["output"] = result.output
    if result.duration_ms is not None:
        payload["duration_ms"] = result.duration_ms
    payload["usage"] = result.usage
    payload["cost_usd"] = result.cost_usd
    payload["error"] = (
        None
        if error is None
        else {"code": error.code, "message": error.message, **result.error_extra}
    )
    if result.has_structured_output or result.structured_output is not None:
        payload["structured_output"] = result.structured_output
    for key in ("items", "dropped"):
        if key in result.extra:
            payload[key] = result.extra[key]
    return payload


def step_result(payload: Mapping[str, Any]) -> StepResult:
    error = payload["error"]
    duration_ms = payload.get("duration_ms")
    extra = {key: value for key, value in payload.items() if key not in _CORE_RESULT_KEYS}
    error_extra = (
        {}
        if error is None
        else {
            key: value for key, value in error.items() if key not in {"code", "message", "summary"}
        }
    )
    return StepResult(
        status=payload["status"],
        exit_code=payload["exit_code"],
        output=payload["output"],
        duration_ms=duration_ms if type(duration_ms) is int else None,
        usage=payload["usage"],
        cost_usd=payload["cost_usd"],
        error=None
        if error is None
        else ResultError(error["code"], error["message"], error.get("summary")),
        structured_output=payload.get("structured_output"),
        has_structured_output="structured_output" in payload,
        error_extra=error_extra,
        extra=extra,
    )


def parse_step_result(raw: bytes | bytearray) -> StepResult:
    try:
        value = _loads_strict(raw.decode("utf-8"))
    except RecursionError as error:
        raise ValueError("result nesting is too deep") from error
    if not isinstance(value, dict):
        problem: str | None = "result is not a JSON object"
    else:
        problem = _shape_problem(value)
        if problem is None:
            return step_result(value)
    raise ValueError(problem)


def step_prompt(config: Config, step: WorkflowStep) -> str | None:
    profile = config.profiles.get(step.selector)
    template = None if profile is None else profile.prompt
    return None if template is None else template.prompt


def workflow_prompts(config: Config, workflow: Workflow) -> dict[str, str | None]:
    return {step.selector: step_prompt(config, step) for step in workflow.steps}


def consumes_input(workflow: Workflow) -> bool:
    return any(not step.after and step.input == "upstream" for step in workflow.steps)


def workflow_parameter_names(config: Config, workflow: Workflow) -> tuple[str, ...]:
    return workflow_parameters(workflow, workflow_prompts(config, workflow))


def workflow_parameters(workflow: Workflow, prompts: Mapping[str, str | None]) -> tuple[str, ...]:
    names = (
        name
        for step in workflow.steps
        for name in _user_parameters(step, prompts.get(step.selector))
    )
    return tuple(dict.fromkeys(names))


def step_parameters(
    step: WorkflowStep, prompt: str | None, values: Mapping[str, str]
) -> dict[str, str]:
    return {name: values[name] for name in _user_parameters(step, prompt)}


def _trimmed_output(output: str) -> str:
    return output.removesuffix("\n")


def join_outputs(blocks: tuple[tuple[str, str], ...]) -> str | None:
    present = tuple((step, _trimmed_output(output)) for step, output in blocks if output.strip())
    if not present:
        return None
    if len(present) == 1:
        return present[0][1]
    return "\n\n".join(f"## {step}\n\n{text}" for step, text in present)


def step_input(step: WorkflowStep, outputs: Mapping[str, str], base: str | None) -> str | None:
    return _upstream_input(step, outputs, base, ())


def instance_input(
    step: WorkflowStep, item: str, outputs: Mapping[str, str], base: str | None
) -> str | None:
    if step.as_parameter is None:
        return item
    return _upstream_input(step, outputs, base, (step.each,))


def _upstream_input(
    step: WorkflowStep,
    outputs: Mapping[str, str],
    base: str | None,
    excluded: Collection[str | None],
) -> str | None:
    match step.input:
        case "none":
            return None
        case "upstream":
            if not step.after:
                return base
            skipped = frozenset((*step.bind.values(), *excluded))
            return join_outputs(
                tuple((name, outputs[name]) for name in step.after if name not in skipped)
            )
        case _:
            assert_never(step.input)


def step_arguments(
    step: WorkflowStep,
    prompt: str | None,
    passthrough: tuple[str, ...],
    *,
    values: Mapping[str, str],
    outputs: Mapping[str, str],
) -> tuple[str, ...]:
    parameters = tuple(
        argument
        for name in template_parameters(prompt or "")
        for argument in ("--param", f"{name}={_parameter_value(step, name, values, outputs)}")
    )
    return (step.selector, "--json", "--no-notify", *passthrough, *parameters)


def instance_arguments(
    step: WorkflowStep,
    prompt: str | None,
    item: str,
    passthrough: tuple[str, ...],
    *,
    values: Mapping[str, str],
    outputs: Mapping[str, str],
) -> tuple[str, ...]:
    if step.as_parameter is None:
        return step_arguments(step, prompt, passthrough, values=values, outputs=outputs)
    return step_arguments(
        step, prompt, passthrough, values={**values, step.as_parameter: item}, outputs=outputs
    )


class InputLimit(NamedTuple):
    size: int
    text: str


_NO_INPUT = "has no prompt and received no input"


def step_problem(step: str, problem: PratError) -> str:
    separator = " " if str(problem) == _NO_INPUT else ": "
    return f"step '{step}'{separator}{problem}"


def input_problem(
    step: WorkflowStep,
    prompt: str | None,
    text: str | None,
    outputs: Mapping[str, str],
    item: str | None = None,
    *,
    limit: InputLimit | None,
) -> str | None:
    if prompt is None and text is None:
        return _NO_INPUT
    empty = next((name for name, source in step.bind.items() if not outputs[source].strip()), None)
    if empty is not None:
        return f"binds parameter '{empty}' to the empty output of step '{step.bind[empty]}'"
    parameter = () if item is None or step.as_parameter is None else (item,)
    bound = tuple(_trimmed_output(outputs[source]) for source in step.bind.values())
    values = (text or "", *parameter, *bound)
    if limit is None:
        return None
    size = sum(len(value.encode("utf-8")) for value in values)
    if size > limit.size:
        return (
            f"input and bound parameters are {size} bytes; the limit is {limit.text}; "
            "raise max_prompt to send more"
        )
    return None


class EachItems(NamedTuple):
    items: tuple[str, ...]
    dropped: int


def each_items(step: WorkflowStep, upstream: StepResult) -> EachItems:
    match step.split:
        case "lines":
            items = _line_items(upstream.output)
            kept = items[: step.max_items]
            dropped = max(0, len(items) - step.max_items)
        case "json":
            kept, dropped = _json_items(step.each, upstream, step.max_items)
        case _:
            assert_never(step.split)
    if not dropped:
        return EachItems(kept, 0)
    match step.overflow:
        case "truncate":
            return EachItems(kept, dropped)
        case "error":
            total = len(kept) + dropped
            message = (
                f"output of step '{step.each}' has {total} items, "
                f"more than the {step.max_items} item limit"
            )
            raise PratError(message, code=INVALID_ARGUMENTS)
        case _:
            assert_never(step.overflow)


def item_labels(items: tuple[str, ...]) -> tuple[str, ...]:
    counts = Counter(items)
    return tuple(
        item if counts[item] == 1 and _labelable(item) else f"#{index}"
        for index, item in enumerate(items, 1)
    )


def each_result(
    step: WorkflowStep,
    listed: EachItems,
    instances: tuple[StepOutcome, ...],
) -> StepResult:
    items = listed.items
    complete = len(instances) == len(items)
    labels = item_labels(items)
    indexed = tuple(
        (outcome.index, outcome.result) for outcome in instances if outcome.index is not None
    )
    finished = dict(sorted(indexed, key=lambda pair: pair[0]))
    failure = next(((index, result) for index, result in indexed if not _succeeded(result)), None)
    reports = tuple(finished.values())
    aggregate = StepResult(
        status="success",
        exit_code=0,
        output="",
        duration_ms=sum(result.duration_ms or 0 for result in reports),
        usage=_summed_usage(reports),
        cost_usd=_sum_present(result.cost_usd for result in reports),
        error=None,
    )
    if failure is not None:
        index, failed = failure
        error = _prefixed(failed.error, f"item '{labels[index]}': ")
        summary = replace(aggregate, status=failed.status, exit_code=failed.exit_code, error=error)
    elif not complete:
        summary = replace(aggregate, status="skipped")
    else:
        blocks = tuple(
            (f"{step.name}[{labels[index]}]", finished[index].output) for index in finished
        )
        summary = _joined(aggregate, join_outputs(blocks) or "")
    entries = [
        _item_entry(item, labels[index], finished.get(index)) for index, item in enumerate(items)
    ]
    return _with_items(summary, entries, listed.dropped)


def ready_work(
    workflow: Workflow,
    *,
    items: Mapping[str, tuple[str, ...]],
    succeeded: AbstractSet[str],
    started: AbstractSet[str],
    launched: Mapping[str, int],
    running: Mapping[str, int],
) -> tuple[tuple[WorkflowStep, int | None], ...]:
    ready = tuple(
        work
        for step in workflow.steps
        if all(name in succeeded for name in step.after)
        for work in _step_work(step, items, started, launched, running)
    )
    if workflow.parallel:
        return ready
    return () if any(running.values()) else ready[:1]


def final_steps(workflow: Workflow) -> tuple[str, ...]:
    upstream = frozenset(name for step in workflow.steps for name in step.after)
    return tuple(step.name for step in workflow.steps if step.name not in upstream)


def workflow_result(
    name: str,
    workflow: Workflow,
    outcomes: tuple[StepOutcome, ...],
    duration_ms: int,
    interrupted_by: int | None,
    items: Mapping[str, EachItems],
) -> WorkflowResult:
    direct = {outcome.step: outcome.result for outcome in outcomes if outcome.index is None}
    results = {
        step.name: result
        for step in workflow.steps
        if (result := _step_outcome(step, direct, outcomes, items)) is not None
    }
    declared = _reported(workflow, outcomes)
    failure = _first_failure(workflow, outcomes, results)
    status, exit_code, output, error, summary = _summary(workflow, results, failure, interrupted_by)
    payload: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "workflow": name,
        "status": status,
        "exit_code": exit_code,
        "output": output,
        "duration_ms": duration_ms,
        "usage": _summed_usage(declared),
        "cost_usd": _sum_present(result.cost_usd for result in declared),
        "error": error,
        "steps": [
            {"step": step.name, **results[step.name].payload}
            if step.name in results
            else _skipped_entry(step)
            for step in workflow.steps
        ],
    }
    return WorkflowResult(
        payload=payload,
        summary=summary,
        status=status,
        exit_code=exit_code,
        duration_ms=duration_ms,
    )


def synthesized_result(
    status: str, code: Code, message: str, exit_code: int | None = None
) -> StepResult:
    return step_result(_synthesized_payload(status, code, message, exit_code))


def interrupted_result(signum: int) -> StepResult:
    return synthesized_result(
        "interrupted", INTERRUPTED, interrupted_message(signum), SIGNAL_EXIT_BASE + signum
    )


def _synthesized_payload(
    status: str, code: Code, message: str, exit_code: int | None
) -> dict[str, object]:
    return {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "exit_code": exit_code_for(code) if exit_code is None else exit_code,
        "output": "",
        "duration_ms": 0,
        "usage": None,
        "cost_usd": None,
        "error": {"code": code, "message": message},
    }


def early_result(
    name: str, status: str, code: Code, message: str, exit_code: int | None = None
) -> dict[str, object]:
    failure = _synthesized_payload(status, code, message, exit_code)
    return {"schema_version": SCHEMA_VERSION, "workflow": name} | failure | {"steps": []}


def _line_items(output: str) -> tuple[str, ...]:
    lines = (line.strip() for line in _trimmed_output(output).split("\n"))
    return tuple(line for line in lines if line)


def _json_items(
    source: str | None, result: StepResult, max_items: int
) -> tuple[tuple[str, ...], int]:
    structured = result.structured_output
    value = structured if isinstance(structured, list) else _parsed(source, result.output)
    if not isinstance(value, list):
        raise PratError(f"output of step '{source}' is not a JSON array", code=INVALID_ARGUMENTS)
    kept: list[str] = []
    dropped = 0
    for element in value:
        if not _present_json_item(element):
            continue
        if len(kept) < max_items:
            try:
                text = _encodable(_item_text(element))
            except (ValueError, RecursionError):
                raise PratError(_invalid_json(source), code=INVALID_ARGUMENTS) from None
            kept.append(text)
        else:
            dropped += 1
    return tuple(kept), dropped


def _present_json_item(element: object) -> bool:
    if element is None:
        return False
    return not isinstance(element, str) or bool(element.strip())


def _loads_strict(text: str) -> object:
    return json.loads(text, parse_constant=_reject_constant, parse_float=_finite_float)


def _parsed(source: str | None, output: str) -> object:
    for text in (output, extract_code(output)):
        try:
            return _loads_strict(text)
        except (ValueError, RecursionError):
            continue
    raise PratError(_invalid_json(source), code=INVALID_ARGUMENTS)


def _invalid_json(source: str | None) -> str:
    return f"output of step '{source}' is not valid JSON"


def _reject_constant(constant: str) -> object:
    raise ValueError(f"nonfinite number {constant}")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"nonfinite number {text}")
    return value


def _item_text(element: object) -> str:
    if isinstance(element, str):
        return element
    if isinstance(element, list | dict):
        return json.dumps(element, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return json.dumps(element, allow_nan=False)


def _encodable(text: str) -> str:
    text.encode("utf-8")
    return text


def _labelable(item: str) -> bool:
    return (
        len(item) <= _LABEL_CHARACTERS
        and _INDEX_LABEL.fullmatch(item) is None
        and item.splitlines() == [item]
        and all(
            unicodedata.category(character) != "Cc" and character not in _BIDI_CONTROLS
            for character in item
        )
    )


def _succeeded(result: StepResult) -> bool:
    return result.status == "success"


def _joined(aggregate: StepResult, output: str) -> StepResult:
    if not _oversized(output):
        return replace(aggregate, output=output)
    error = ResultError(STDOUT_LIMIT_EXCEEDED, _join_limit_message())
    exit_code = exit_code_for(STDOUT_LIMIT_EXCEEDED)
    return replace(aggregate, status="error", exit_code=exit_code, error=error)


def _oversized(output: str) -> bool:
    return len(output.encode("utf-8")) > WORKFLOW_RESULT_BYTES


def _join_limit_message() -> str:
    return f"joined output exceeds the {WORKFLOW_RESULT_BYTES} byte limit"


def cannot_start_result(
    name: str, workflow: Workflow, problems: Sequence[tuple[WorkflowStep, PratError]]
) -> dict[str, object]:
    step, first = problems[0]
    payload = early_result(
        name, "error", first.code, step_problem(step.name, first), first.exit_code
    )
    records = [
        {"step": failing.name, "code": problem.code, "message": str(problem)}
        for failing, problem in problems
    ]
    steps = [_skipped_entry(entry) for entry in workflow.steps]
    return payload | {"steps": steps, "problems": records}


def _skipped_entry(step: WorkflowStep) -> dict[str, object]:
    entry: dict[str, object] = {"step": step.name, "status": "skipped"}
    return entry if step.each is None else entry | {"items": []}


def _item_entry(item: str, label: str, result: StepResult | None) -> dict[str, object]:
    if result is None:
        return {"item": item, "label": label, "status": "skipped"}
    return {"item": item, "label": label, **result.payload}


def _with_items(result: StepResult, entries: list[dict[str, object]], dropped: int) -> StepResult:
    return replace(
        result,
        duration_ms=result.duration_ms or 0,
        structured_output=None,
        has_structured_output=False,
        extra={"items": entries, "dropped": dropped},
    )


def _step_work(
    step: WorkflowStep,
    items: Mapping[str, tuple[str, ...]],
    started: AbstractSet[str],
    launched: Mapping[str, int],
    running: Mapping[str, int],
) -> tuple[tuple[WorkflowStep, int | None], ...]:
    if step.each is None or step.name not in items:
        return () if step.name in started else ((step, None),)
    first = launched.get(step.name, 0)
    slots = max(0, step.max_parallel - running.get(step.name, 0))
    last = min(first + slots, len(items[step.name]))
    return tuple((step, index) for index in range(first, last))


def _step_outcome(
    step: WorkflowStep,
    direct: Mapping[str, StepResult],
    outcomes: tuple[StepOutcome, ...],
    items: Mapping[str, EachItems],
) -> StepResult | None:
    if step.each is None:
        return direct.get(step.name)
    if step.name in direct:
        return _with_items(direct[step.name], [], 0)
    if step.name not in items:
        return None
    instances = _instances(step.name, outcomes)
    return each_result(step, items[step.name], instances)


def _instances(name: str, outcomes: tuple[StepOutcome, ...]) -> tuple[StepOutcome, ...]:
    return tuple(
        outcome for outcome in outcomes if outcome.step == name and outcome.index is not None
    )


def _reported(workflow: Workflow, outcomes: tuple[StepOutcome, ...]) -> tuple[StepResult, ...]:
    return tuple(
        outcome.result
        for step in workflow.steps
        for outcome in sorted(
            (outcome for outcome in outcomes if outcome.step == step.name), key=_item_order
        )
    )


def _item_order(outcome: StepOutcome) -> int:
    return -1 if outcome.index is None else outcome.index


def _first_failure(
    workflow: Workflow, outcomes: tuple[StepOutcome, ...], results: Mapping[str, StepResult]
) -> StepOutcome | None:
    failing = tuple(
        (_failure_position(step.name, outcomes), declared, step.name)
        for declared, step in enumerate(workflow.steps)
        if step.name in results and _step_failed(step, results[step.name])
    )
    if not failing:
        return None
    _, _, name = min(failing)
    return StepOutcome(name, results[name])


def _step_failed(step: WorkflowStep, result: StepResult) -> bool:
    partial = step.each is not None and result.status == "skipped"
    return not _succeeded(result) and not partial


def _failure_position(name: str, outcomes: tuple[StepOutcome, ...]) -> int:
    positions = tuple(index for index, outcome in enumerate(outcomes) if outcome.step == name)
    failed = (index for index in positions if not _succeeded(outcomes[index].result))
    return next(failed, positions[-1])


def _user_parameters(step: WorkflowStep, prompt: str | None) -> tuple[str, ...]:
    return tuple(
        name
        for name in template_parameters(prompt or "")
        if name not in step.bind and name != step.as_parameter
    )


def _parameter_value(
    step: WorkflowStep, name: str, values: Mapping[str, str], outputs: Mapping[str, str]
) -> str:
    source = step.bind.get(name)
    return values[name] if source is None else _trimmed_output(outputs[source])


def _summary(
    workflow: Workflow,
    results: Mapping[str, StepResult],
    failure: StepOutcome | None,
    interrupted_by: int | None,
) -> tuple[str, int, str, dict[str, str] | None, str | None]:
    if interrupted_by is not None:
        message = interrupted_message(interrupted_by)
        error = {"code": INTERRUPTED, "message": message}
        return "interrupted", SIGNAL_EXIT_BASE + interrupted_by, "", error, message
    if failure is not None:
        result = failure.result
        prefixed = _prefixed(result.error, f"step '{failure.step}': ")
        error = {"code": prefixed.code, "message": prefixed.message}
        summary = prefixed.message if prefixed.summary is None else prefixed.summary
        return result.status, result.exit_code, "", error, summary
    blocks = tuple(
        (step, results[step].output) for step in final_steps(workflow) if step in results
    )
    output = join_outputs(blocks) or ""
    if _oversized(output):
        message = f"final output: {_join_limit_message()}"
        error = {"code": STDOUT_LIMIT_EXCEEDED, "message": message}
        return "error", exit_code_for(STDOUT_LIMIT_EXCEEDED), "", error, message
    return "success", 0, output, None, None


def _error_fields(error: ResultError | None) -> tuple[Code, str]:
    if error is None:
        return INTERNAL_ERROR, "failed without an error report"
    return error.code, error.message


def _prefixed(error: ResultError | None, prefix: str) -> ResultError:
    code, message = _error_fields(error)
    summary = None if error is None or error.summary is None else prefix + error.summary
    return ResultError(code, prefix + message, summary)


def _summed_usage(results: tuple[StepResult, ...]) -> dict[str, int | None] | None:
    reports = tuple(result.usage for result in results if result.usage is not None)
    if not reports:
        return None
    return {name: _sum_present(report.get(name) for report in reports) for name in _USAGE_FIELDS}


def _sum_present[T: (int, float)](values: Iterable[T | None]) -> T | None:
    present = tuple(value for value in values if value is not None)
    total = sum(present[1:], present[0]) if present else None
    return None if isinstance(total, float) and not math.isfinite(total) else total


def _shape_problem(value: Mapping[str, object]) -> str | None:
    invalid = next(
        (key for key, check in _RESULT_FIELDS if key not in value or not check(value[key])), None
    )
    return None if invalid is None else f"field '{invalid}' is missing or has the wrong type"


def _is_str(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _is_int(value: object) -> bool:
    return type(value) is int


def _is_cost(value: object) -> bool:
    if value is None or type(value) is int:
        return True
    return isinstance(value, float) and math.isfinite(value)


def _is_usage(value: object) -> bool:
    return value is None or (
        isinstance(value, dict)
        and all(
            isinstance(key, str) and (item is None or type(item) is int)
            for key, item in value.items()
        )
    )


def _is_error(value: object) -> bool:
    return value is None or (
        isinstance(value, dict)
        and _is_str(value.get("code"))
        and _is_str(value.get("message"))
        and _is_str(value.get("summary", ""))
    )


_RESULT_FIELDS = (
    ("status", _is_str),
    ("exit_code", _is_int),
    ("output", _is_str),
    ("usage", _is_usage),
    ("cost_usd", _is_cost),
    ("error", _is_error),
)
