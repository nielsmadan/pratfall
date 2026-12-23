from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from pratfall.codes import Code
from pratfall.limits import DEFAULT_MAX_PARALLEL, WORKFLOW_EACH_ITEMS

type JsonValue = bool | int | float | str | list[JsonValue] | dict[str, JsonValue] | None

Activity = Literal["starting", "working", "reasoning", "tool", "answering", "finishing"]
ResultStatus = Literal["success", "error", "interrupted", "timeout"]

NotifyMethod = Literal["auto", "osc9", "osc777", "osc99", "bel"]
NOTIFY_METHODS: tuple[NotifyMethod, ...] = ("auto", "osc9", "osc777", "osc99", "bel")
PROVIDERS = ("openrouter",)


@dataclass(frozen=True)
class Capabilities:
    model: bool = True
    provider: bool = False
    effort: bool = False
    effort_values: tuple[str, ...] = ()
    budgets: frozenset[str] = frozenset()
    fast: bool = False
    add_dirs: bool = False
    attachments: bool = False
    attachment_types: tuple[str, ...] = ()
    attachment_max_count: int | None = None
    instructions: bool = False
    schema: bool = False
    session_id: bool = False
    reports_session_id: bool = False


@dataclass(frozen=True)
class AgentSpec:
    name: str
    label: str
    aliases: tuple[str, ...]
    command: tuple[str, ...]
    capabilities: Capabilities = Capabilities()
    version_args: tuple[str, ...] = ("--version",)


MAX_TURNS = 4_294_967_295
NO_TIMEOUT = 0.0


@dataclass(frozen=True)
class Options:
    model: str | None = None
    provider: str | None = None
    effort: str | None = None
    timeout: float | None = None
    max_prompt: int | None = None
    max_budget_usd: float | None = None
    max_turns: int | None = None
    fast: bool | None = None
    add_dirs: tuple[str, ...] | None = None
    attachments: tuple[str, ...] | None = None
    instructions: str | None = None
    instructions_file: str | None = None
    schema: str | None = None
    session_id: str | None = None
    native_args: tuple[str, ...] | None = None
    notify: bool | None = None
    notify_method: NotifyMethod | None = None
    notify_after: float | None = None
    command_prefix: tuple[str, ...] | None = None
    env: tuple[tuple[str, str], ...] | None = None


@dataclass(frozen=True)
class OptionOrigin:
    label: str
    code: Code = "invalid_config"
    table: str | None = None
    source: Path | None = None


@dataclass(frozen=True)
class PromptTemplate:
    prompt: str
    source: Path


@dataclass(frozen=True)
class ProfileLayer:
    name: str
    agent: str | None
    options: Options
    source: Path
    extends: str | None = None
    prompt: str | None = None


@dataclass(frozen=True)
class Profile:
    agent: str
    options: Options = Options()
    source: Path | None = None
    layers: tuple[ProfileLayer, ...] = ()
    prompt: PromptTemplate | None = None


@dataclass(frozen=True)
class WorkflowStep:
    name: str
    selector: str
    after: tuple[str, ...]
    input: Literal["upstream", "none"] = "upstream"
    bind: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    each: str | None = None
    split: Literal["lines", "json"] = "lines"
    as_parameter: str | None = None
    max_parallel: int = DEFAULT_MAX_PARALLEL
    max_items: int = WORKFLOW_EACH_ITEMS
    overflow: Literal["error", "truncate"] = "error"


@dataclass(frozen=True)
class Workflow:
    steps: tuple[WorkflowStep, ...]
    source: Path
    parallel: bool = True


@dataclass(frozen=True)
class Config:
    path: Path
    exists: bool = False
    defaults: Options = Options()
    commands: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: MappingProxyType({}))
    command_prefixes: Mapping[str, tuple[str, ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    profiles: Mapping[str, Profile] = field(default_factory=lambda: MappingProxyType({}))
    profile_layers: Mapping[str, ProfileLayer] = field(default_factory=lambda: MappingProxyType({}))
    sources: tuple[Path, ...] = ()
    warnings: tuple[str, ...] = ()
    default_sources: Mapping[str, Path] = field(default_factory=lambda: MappingProxyType({}))
    templates: Mapping[str, PromptTemplate] = field(default_factory=lambda: MappingProxyType({}))
    workflows: Mapping[str, Workflow] = field(default_factory=lambda: MappingProxyType({}))
    local_digest: str | None = None
    local_source: Path | None = None
    replaced: Mapping[str, Path] = field(default_factory=lambda: MappingProxyType({}))
    shadowed: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    blocked: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True)
class PreparedSchema:
    text: str
    value: JsonValue
    path: str | None = None


@dataclass(frozen=True)
class ResolvedProfile:
    agent: AgentSpec
    profile: str | None
    command: tuple[str, ...]
    options: Options
    prepared_schema: PreparedSchema | None = None


@dataclass(frozen=True)
class Invocation:
    argv: tuple[str, ...]
    stdin: bytes
    env: tuple[tuple[str, str], ...] = ()
    private_env: tuple[str, ...] = ()


@dataclass(frozen=True)
class Usage:
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    cache_write_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_output_tokens: int | None = None


@dataclass(frozen=True)
class ResultError:
    code: Code
    message: str
    summary: str | None = None


@dataclass(frozen=True)
class DecodedOutput:
    output: str = ""
    session_id: str | None = None
    usage: Usage | None = None
    error: ResultError | None = None
    timed_out: bool = False
    reported_models: tuple[str, ...] | None = None
    cost_usd: int | float | None = None
    structured_output: JsonValue = None
    structured_output_present: bool = False


@dataclass(frozen=True)
class RawCapture:
    stdout: bytes = b""


@dataclass(frozen=True)
class ConsumedCapture:
    decoded: DecodedOutput


Capture = RawCapture | ConsumedCapture


@dataclass(frozen=True)
class NormalizedResult:
    agent: str | None
    profile: str | None
    model: str | None
    status: ResultStatus
    output: str
    exit_code: int
    native_exit_code: int | None
    native_signal: str | None
    duration_ms: int
    usage: Usage | None
    error: ResultError | None
    reported_models: tuple[str, ...] | None
    cost_usd: int | float | None
    native_session_id: str | None = None
    structured_output: JsonValue = None
    structured_output_present: bool = False
