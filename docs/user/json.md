# JSON output

Use `--json` to write one versioned result object to stdout. Diagnostics stay on stderr;
`--progress` adds bounded live activity there without changing the JSON fields.
Read fields by name: their order can differ on errors found while reading the config or the
command line.

- [Conventions](#conventions)
- [Run results](#run-results)
- [Schema answers](#schema-answers)
- [Models, usage, and cost](#models-usage-and-cost)
- [Workflow results](#workflow-results)
- [Errors and partial results](#errors-and-partial-results)
- [Previews and management commands](#previews-and-management-commands)
- [Help pages](#help-pages)

## Conventions

Every `--json` output follows these rules:

- `--json` prints exactly one object on stdout, with `schema_version`, for every command that has
  a result, including help. Only `prat completion` is exempt.
- Every JSON failure carries a `status` other than `success` (`error`, or `timeout` and
  `interrupted` for those failures), `exit_code` and `error: {code, message}`. A run that fails
  before launch also carries the other run fields: `output` is `""`, `duration_ms` is `0`,
  `agent`, `profile` and `model` are set once the selector resolved, and the rest are null.
  Success is the exit code, or an `error` that is null or absent.
- Keys are snake_case and equal the config key where one exists.
- A key has one meaning and one type everywhere it appears.
- Values a script compares are lowercase tokens, such as `success`, `invalid_config` or `inline`.
  Prose appears only in `message`-like fields.
- A definition carries its own `name`. A report names what it ran by type: `agent`, `profile`,
  `workflow`, `step` or `item`.
- `null` means the agent decides. A default that Pratfall applies shows its value.
- Durations are integers in milliseconds with an `_ms` suffix. Settings keep their config units,
  such as `timeout` in seconds, emitted as a float (`3600.0`). `timeout` `0` (`0.0`) means no
  timeout and `null` means not set, in profile options, help settings and the dry-run preview
  alike; text output shows `none`.
- `error.message` is the same text Pratfall prints on stderr without `--json`: lowercase, no
  trailing period, naming the flag or config key and the rejected value, such as
  `--effort 'ultra': Claude Code accepts low, medium, high, xhigh, max`. Its wording can change;
  match `error.code`.

## Run results

For example, `prat cx --model gpt-5.6-luna --json "review this change"` returns an object like:

```json
{
  "schema_version": 1,
  "agent": "codex",
  "profile": null,
  "model": "gpt-5.6-luna",
  "status": "success",
  "output": "Final answer",
  "exit_code": 0,
  "native_exit_code": 0,
  "native_signal": null,
  "duration_ms": 1234,
  "usage": {
    "input_tokens": 24901,
    "cached_input_tokens": 8960,
    "cache_write_input_tokens": null,
    "output_tokens": 812,
    "reasoning_output_tokens": 256
  },
  "error": null,
  "reported_models": null,
  "cost_usd": null,
  "native_session_id": "019a7f3e-5b1c-7d2a-9e4f-0c8b6a2d1e53",
  "structured_output": null
}
```

`status` is `success`, `error`, `timeout`, or `interrupted`. Success has `exit_code: 0` and
`error: null`. `interrupted` means Pratfall itself received the signal; an agent that dies from a
signal on its own, such as one the kernel kills for running out of memory, is an `error` with
code `native_signal`.

`native_exit_code` is the agent's exit status, and null when it never exited normally.
`native_signal` is the name of the signal the agent died from, such as `"SIGKILL"`, and null when
no signal ended the agent or the signal has no name. When a signal ended the agent,
`native_exit_code` is null, so `native_exit_code` is never negative; with error code
`native_signal`, `exit_code` minus 128 is the signal's number, named or not. An agent killed by
SIGKILL reports:

```json
{
  "status": "error",
  "exit_code": 137,
  "native_exit_code": null,
  "native_signal": "SIGKILL",
  "error": {"code": "native_signal", "message": "Claude Code died from SIGKILL (signal 9)"}
}
```

When Pratfall stops the agent itself, because Pratfall was interrupted, the run timed out or the
agent exceeded an output limit, and the signal Pratfall sent ends the agent, `native_signal` names
it, such as `"SIGTERM"`, while `status` and `error` report why Pratfall stopped it.

`output` never ends in a carriage return or newline unless `-x` extracts a code block: Pratfall
removes trailing CR/LF from every agent's answer, including partial answers. For text adapters,
`output` contains complete native stdout, which may include banners and progress text. When Claude
Code marks its result as an error (`is_error: true`), or an OpenClaw error payload
(`isError: true`) has the same text as `final`, that text goes to `error.message` and `output` is
`""`; a partial answer from a failed run stays in `output`.

With `-x` or `--extract`, only `output` changes to the exact body of the first fenced code block,
including its original indentation and line endings. An empty block yields `""`; a missing or
unclosed first fence leaves the entire answer unchanged. This also applies to partial answers
on failure, preserving all other fields, exit codes, and raw trace output. See
[code extraction](running.md#extract-code) for the fence grammar. Unlike ordinary text emission,
the JSON string does not receive a final newline. Dry-run previews are unaffected.

## Schema answers

`--schema PATH` requests structured output from supported agents. `output` remains a string,
containing the compact JSON answer; `structured_output` carries the same parsed JSON value.
For example, an answer can have `"output": "{\"count\":2}"` and
`"structured_output": {"count":2}`. The envelope remains `schema_version: 1`.
Ordinary and validation-error envelopes include `structured_output: null`.

JSON null is a present answer when `output` is `"null"`; false, zero, empty strings, arrays and
objects also remain distinct from missing output. Missing or malformed required output fails with
`protocol_error` (invalid Unicode uses `output_encoding`). Safe partial answers and accounting
survive errors, native nonzero exits, timeouts and interruption.
Codex selects only the last completed message and requires successful turn completion. Qwen
(v0.24+) reads native `structured_result` from the terminal success, even when its value is null;
intermediate tool arguments and child messages do not supply a final answer.
`--extract` and schema output cannot be combined. See [schema output](running.md#request-schema-output).

## Models, usage, and cost

| Field | Meaning |
| --- | --- |
| `model` | Requested model after resolving settings; null when using native defaults. |
| `reported_models` | List of distinct native model identifiers in observed order, or null if unknown. May include supporting calls, not just models that generated final text. |
| `cost_usd` | Native run cost in US dollars: a finite, nonnegative number, or null if unknown. This is not a subscription-billing guarantee. |
| `usage` | Native token counters, or null if unknown. Individual counters can also be null. |
| `native_session_id` | The session this run used: what the agent reported, else the id requested with `--session-id`, else null. Agents with the `reports_session_id` capability report one; the rest leave it null. A reported id that is blank or cannot be encoded is dropped rather than emitted. |

Unknown model and cost data stay null; Pratfall does not substitute the requested model or zero.
Copilot credits are not converted to USD.

The token counters are `input_tokens`, `cached_input_tokens`, `cache_write_input_tokens`,
`output_tokens`, and `reasoning_output_tokens`. They retain each native protocol's meaning.
Some native input totals already include cached tokens, so adding `input_tokens` and
`cached_input_tokens` can double-count them.

Agent-specific accounting rules:

- **Claude Code:** a run with `provider` set reports `cost_usd` as null, because the native figure
  assumes Anthropic pricing.
- **Qwen:** models come only from root assistant messages; usage comes from the final result.
- **Amp:** uses optional final-result usage and reports no model identity or USD cost.
- **Reasonix:** `model` selects a configured provider name. It reports native input, output, and
  cache-read counts. Cache-write counts stay null because its cache-creation field means cache
  misses. `cost_usd` stays null because its cost alias may use another currency.

Goose reports native USD cost when available; its token inclusion semantics remain unverified,
so usage stays null. Kimi Code reports its returned session ID but no token or cost accounting.

Amp and Vibe have no generic model override.

## Workflow results

`prat WORKFLOW --json` returns one object for the whole [workflow](workflows.md), here one whose
`critique` step failed:

```json
{
  "schema_version": 1,
  "workflow": "write",
  "status": "error",
  "exit_code": 3,
  "output": "",
  "duration_ms": 5120,
  "usage": {
    "input_tokens": 1200,
    "cached_input_tokens": null,
    "cache_write_input_tokens": null,
    "output_tokens": 800,
    "reasoning_output_tokens": null
  },
  "cost_usd": 0.12,
  "error": {"code": "native_exit", "message": "step 'critique': Codex exited with status 3"},
  "steps": [
    {"step": "draft", "schema_version": 1, "agent": "claude", "status": "success", "...": "..."},
    {"step": "critique", "schema_version": 1, "agent": "codex", "status": "error", "exit_code": 3, "...": "..."},
    {"step": "polish", "schema_version": 1, "agent": "gemini", "status": "success", "...": "..."},
    {"step": "merge", "status": "skipped"}
  ]
}
```

`output` is the joined output of the final steps, and `""` on failure or interruption. `usage` sums
each counter over the steps that report it, with a counter null when none does, and is null when
no step reports usage. `cost_usd` is likewise summed; if the aggregate overflows to a nonfinite
number, it is null while individual costs remain intact. This also applies to `each` aggregates.
`duration_ms` is the workflow's wall time.

Every declared step appears in `steps`, in declared order. A step that ran carries its
[run result](#run-results) fields after `step`; a step that never started is
`{"step": NAME, "status": "skipped"}`. A step Pratfall could not launch or whose child returned an
unusable result carries a synthesized result with `output: ""`, null `usage` and `cost_usd`, and
an `error`. It has only `schema_version`, `status`, `exit_code`, `output`, `duration_ms`, `usage`,
`cost_usd` and `error`: the run-result keys `agent`, `profile`, `model`, `native_exit_code`,
`native_signal`, `reported_models`, `native_session_id` and `structured_output` are absent. A workflow `status` and `exit_code` are the first failed step's; on interruption they
are `interrupted` and `128 + signal`, with error code `interrupted`. An error that stops the
workflow before any step launches, such as a bad parameter, reports `steps: []` and
`duration_ms: 0`. When a step fails the [checks before the first
launch](workflows.md#failure-and-interruption), for a real run or `--dry-run`, every declared step
is `skipped` instead, `error` and `exit_code` come from the first failing step, and `problems`
lists every failing step in order as `{"step", "code", "message"}`. `error.message` names the
failing step as `step 'NAME': MESSAGE`, or `step 'NAME' has no prompt and received no input` for a
step with neither. A result that
crosses the shared 64 MiB [workflow result budget](workflows.md#failure-and-interruption) is a
synthesized `stdout_limit_exceeded` failure of that step or instance. When only the joined final
output exceeds 64 MiB, the workflow fails with `stdout_limit_exceeded`, every step keeps its
result, and the message is `final output: MESSAGE`.

A step with [`each`](workflows.md#fan-out-over-items) reports only `step`, `status`, `exit_code`,
`output`, `duration_ms`, `usage`, `cost_usd`, `error`, `items` and `dropped`, in that order, with
no `schema_version`, `agent` or `profile`. `items` is an array in item order. Each entry has `item`
(the item text), `label` and, for an instance that ran, the instance's
[run result](#run-results) fields. An instance that never started is
`{"item": TEXT, "label": LABEL, "status": "skipped"}`. A failed instance's error reaches the step as
`item 'LABEL': MESSAGE`. An `each` step stopped by another step's failure before all instances
finished has status `skipped`, and an empty list gives `items: []` with status `success`. An `each`
step that never started, or that failed before its items were known, is
`{"step": NAME, "status": "skipped", "items": []}` or a synthesized error result with `items: []`
and `dropped: 0`.

`dropped` is the number of items cut by `overflow = "truncate"`, and 0 otherwise. The cut items
have no entry in `items`. The never-started entry above has no `dropped` key.

With `--dry-run --json` the preview is:

```json
{
  "schema_version": 1,
  "workflow": "write",
  "dry_run": true,
  "parameters": {"topic": "tide pools"},
  "steps": [
    {
      "step": "draft",
      "profile": "draft",
      "after": [],
      "input": "upstream",
      "bind": {},
      "each": null,
      "split": null,
      "as": null,
      "max_parallel": null,
      "max_items": null,
      "overflow": null,
      "parameters": {"topic": "tide pools"},
      "invocation": {
        "schema_version": 1,
        "dry_run": true,
        "agent": "claude",
        "profile": "draft",
        "model": null,
        "fast": null,
        "argv": ["claude", "-p", "--output-format", "json"],
        "cwd": "/home/u/repo",
        "timeout": 3600.0,
        "max_prompt": 4194304,
        "stdin_bytes": 36,
        "prompt": "Write a short summary of tide pools."
      }
    }
  ]
}
```

Each step's `invocation` is the object `prat PROFILE --dry-run --json` prints for that step, with
the same keys, `prompt` included. Output that does not exist yet appears as `<output of STEP>` and
`<item of STEP>` markers, as in the [text preview](workflows.md#preview-a-workflow).

Two errors are reported before Pratfall treats the selector as a workflow and use the plain
[run shape](#run-results): a flag value that fails to parse, such as `--timeout abc`, and a config
problem in the workflow itself, such as a `bind` or `each` source that is not an ancestor or a step
naming an unknown selector. Read `error` and `exit_code`; `workflow` and `steps` are absent.

A `workflows` record has `name`, `parallel`, `parameters`, the defining file's absolute `source`, and `steps`,
each with `name`, `profile`, `after`, `input`, `bind`, `each`, `split`, `as`, `max_parallel`,
`max_items` and `overflow`. `each` and `as` are null when unset, and `split`, `max_parallel`,
`max_items` and `overflow` are null without `each`; with `each` they hold the effective values
(`max_parallel` 64 for `"all"`, `max_items` 4096 and `overflow` `"error"` by default). The dry-run
steps carry the same keys, plus `invocation`.

## Errors and partial results

On failure, `error` contains a stable `code` and a human-readable `message`. These are all the
stable error codes and their exit codes:

| `code` | `exit_code` | Meaning |
| --- | --- | --- |
| `invalid_config` | 2 | Configuration file is unreadable, malformed, or rejected. |
| `invalid_arguments` | 2 | Command line, prompt source, or native option is rejected. |
| `executable_not_found` | 127 | Configured command does not exist, or `prat doctor` found no installed agent. |
| `executable_not_executable` | 126 | Configured command exists but cannot be executed. |
| `timeout` | 124 | Run deadline elapsed, or the native CLI reported its own timeout. |
| `interrupted` | `128 + signal` | Pratfall received SIGINT, SIGTERM or SIGHUP; a signal inherited as ignored stays ignored. The message names it, such as `interrupted by SIGHUP (signal 1)`. |
| `native_signal` | `128 + signal` | The native CLI died from a signal Pratfall did not send; `native_signal` names it. |
| `native_exit` | the native status, or 1 | The native CLI exited nonzero without another failure. |
| `protocol_error` | 1 | Native output violated the agent's documented protocol. |
| `provider_error` | 1 | The native CLI reported a provider or model failure. |
| `output_encoding` | 1 | Native output was not valid UTF-8 or not representable text. |
| `output_io_error` | 1 | Pratfall could not read agent output or write diagnostics. |
| `process_io_error` | 1 | Process setup or I/O failed before a result existed. |
| `internal_error` | 1 | Pratfall hit an unexpected failure and normalized it instead of aborting. |
| `stdout_limit_exceeded` | 1 | Native stdout or retained decoder state exceeded its budget. |
| `stderr_limit_exceeded` | 1 | Native stderr exceeded its budget. |
| `unsupported_platform` | 1 | Process execution requires POSIX. |

The three signal- and status-derived exit codes vary per run; all others are fixed. A native
status of 2, 124, 126, 127 or 128 and above would collide with Pratfall's own codes, so it exits 1;
`native_exit_code` keeps the original. Provider and protocol failures exit 1 unless a native
nonzero exit takes precedence.

A `native_exit` `error.message` starts with `LABEL exited with status N` and carries the agent's
diagnostics on the following lines: its captured stderr, then any provider error it reported,
limited to 4,096 characters. The text-mode closing line names only the status, the run's duration
and that provider error, since the stderr is already on the terminal. A workflow step's `error.message` keeps the
same detail.

A rejected option reports `invalid_arguments` when set on the command line and `invalid_config`
when set in defaults or a profile. Rejected native arguments always report `invalid_arguments`.

Failed and timed-out results retain decoded output, usage, models, and cost. Local framing,
state, encoding, and presentation failures retain decoded fields when safe to present.
Two agent-specific cases:

- **Codex:** a completed assistant message is retained as partial output if the turn never
  finishes. The missing `turn.completed` remains a protocol error.
- **Reasonix:** `recovery_paused` is an error even with `native_exit_code: 0`; its partial result
  is retained.

Unexpected failures use `internal_error` and still clean up the owned process group. If the
result was already written, Pratfall reports the failure only on stderr to keep stdout to one
object.

## Previews and management commands

`--dry-run --json` returns a preview containing `dry_run`, `agent`, `profile`, `model`, `fast` (null
when the agent decides), `argv`, `cwd`, `timeout` (`0.0` when it is off), `max_prompt` (the prompt limit that applies, in bytes), the stdin byte
count `stdin_bytes`, and `prompt`, the composed prompt the agent receives whether it goes through
stdin or an argument, rather than a run status. Fixed adapter environment
overrides, such as Kilo's `KILO_NO_DAEMON`, appear in `env` with their values. Variables that may
hold secrets appear in `env_names`, by name only: those a profile's `env` sets and those a provider
sets, such as Claude Code's `ANTHROPIC_*` variables. Active schemas add the original `schema` path and
`schema_transport`: `inline` when the schema's JSON is passed as an argument, `file` when the agent
reads a temporary prepared copy. The text preview says `inline JSON` or `temporary prepared file`.
Prepared temporary paths are labeled placeholders, not reusable filenames. Prompts passed through argv appear in the preview.

Management commands return separate versioned inventory or config objects. Their errors still
contain `status`, `exit_code`, and `error`.

`prat config validate --json` prints one shape whether it passes or fails. `valid` is a boolean.
`files` holds the `{"scope", "path", "exists", "loaded", "trusted"}` records that `prat config
path --json` prints for the same invocation, including `--config`. In these records, here and in
`prat config path` and `prat doctor`, `loaded` is true when the file exists and is allowed to
load, which for a `.pratfile` means it is also trusted. It does not mean the content is valid: a
file with a TOML syntax error or an unknown key is still `"loaded": true`, and the error is in
`problems`. `problems` is an array of
`{"code", "message"}` records in the order the text output prints them, empty when the config is
valid; a malformed value or an untrusted `.pratfile` is one record. `notes` lists, as text, the
local profiles, templates and workflows that replace global ones (empty when there are none). A
failure adds `status`, `exit_code` and `error`, which carries the first record's code and all
messages joined with `; `. When the config files themselves cannot be located, such as an invalid
trust store when a `.pratfile` is found or a `--config` path that cannot be expanded, the result
is the standard error object only, as from `prat config path --json`.

```json
{"schema_version": 1, "status": "error", "exit_code": 2,
 "error": {"code": "invalid_config", "message": "/home/u/repo/.pratfile: profiles.review.extends: unknown profile 'base'"},
 "valid": false,
 "files": [
   {"scope": "global", "path": "/home/u/.config/pratfall/config.toml", "exists": true, "loaded": true, "trusted": null},
   {"scope": "local", "path": "/home/u/repo/.pratfile", "exists": true, "loaded": true, "trusted": true}
 ],
 "problems": [{"code": "invalid_config", "message": "/home/u/repo/.pratfile: profiles.review.extends: unknown profile 'base'"}],
 "notes": []}
```

A passing result has `"valid": true`, `"problems": []` and no `status`, `exit_code` or `error`.

`prat list --json` returns `{"schema_version": 1, "profiles": [...], "workflows": [...],
"templates": [...], "agents": [...]}`; `prat list SECTION --json` returns only that section's key.
Each array holds the records described below (workflows under
[workflow results](#workflow-results)), sorted by name, except `agents`, which follows catalog
order. An agent record has `name`, `label`, `aliases`, `command` (the `[agents.NAME]
command` when one is configured, else the built-in command), `capabilities` (including `fast`,
`provider` and `argument_prompt_limit`: the byte cap on a prompt the agent takes as a command
argument, null for agents that read it from stdin) and the boolean `installed`: whether the
configured executable is found on `PATH`, the same lookup `prat doctor` does. An unknown SECTION is `invalid_arguments`.
`prat completion` prints shell code and rejects `--json` with `invalid_arguments`.
`prat --version --json` returns `{"schema_version": 1, "version": "X.Y.Z"}`. A line with neither a
selector nor a management command, such as `prat --json`, returns the standard error object with
`invalid_arguments`.

`prat config init --json` returns `path`, the file it created, and `created: true`. An existing
file is an error, never `created: false`.

`prat trust --json` and `prat trust --revoke --json` return `path` and the boolean `trusted`.
`prat trust --list --json` returns `directories`, an array of `{"path", "exists"}` records sorted by
path.

A `profiles` record has `name`, `agent`, `extends` (the parent profile or null), `source` (the
defining file's absolute path), `options` (every resolved option; `env` lists variable names only,
never values), `prompt` and `prompt_source`
(the file that defines the prompt), both null without a profile `prompt`, `parameters`, the
prompt's parameter names in order, and `error`, null unless the profile cannot be resolved, such as
one whose `extends` names no profile. A broken profile keeps `name`, `extends`, `source` and
`error`, with `agent`, `options`, `prompt` and `prompt_source` null and `parameters` empty; its
text row reads AGENT `-` and FROM `… (broken; prat config validate)`.

A `templates` record contains `name`, the unexpanded `prompt`, the defining file's absolute `source` path, and
`parameters`, the prompt parameter names in order of first appearance (empty when there are none).
An empty inventory returns an empty array; replacement warnings remain on stderr.

`prat doctor --json` returns `agents`, `files`, `problems` and `notes`. Each `agents` record, in
catalog order, has `agent`, `executable`, `path` (null when not found), the boolean `installed`,
and nullable `version` and `version_error` fields. Without `doctor --versions`, both version fields
stay null and no configured command is launched. `files` and `problems` have the
`config validate --json` shape: the `config path --json` records (empty when the config files
cannot be located), and every config problem as `{"code", "message"}`, followed by
`{"code": "executable_not_found", "message": "no agent is installed"}` when no agent is found and
the search was not interrupted. When `problems` is not empty, the result also carries `status`,
`exit_code` and `error`: the first problem's code, with every message joined by `; `. The exit code
is that code's (2 for a config problem, 127 when no agent is installed), and 0 without problems.
A file fails to load when it has a problem that stops every command: TOML syntax, an unknown key,
a wrong type, an invalid profile name or `version`. That is one problem, followed by the profile
and workflow problems of the files that did load. The agents then use the
commands of each file that loads on its own, or their built-in command, and `notes` names the
files whose agent commands are not applied; `notes` is empty otherwise. A failed version probe is
not a problem and leaves the exit code unchanged. An interrupted probe adds `status: "interrupted"`,
`exit_code` `128 + signal` and an `error` with code `interrupted`.

## Help pages

`--json` with any help form prints the page as one object and exits 0. `prat help X --json`,
`prat X --help --json` and `prat --json help X` print identical bytes for the same topic. An
unknown topic returns the standard error object with `invalid_arguments` (exit 2).

A selector page, such as `prat help weekly --json`, has:

- `kind`: `agent`, `profile` or `workflow`; `name`: the selector as typed, so `cc` stays `cc`.
- `entry`: that selector's record from `prat list --json`; for an alias, the agent record.
- `settings`: the SETTING, VALUE, ORIGIN rows of the text page as `{"name", "value", "origin"}`.
  `value` is the JSON value (`timeout` stays `3600.0`, a list stays a list) and `origin` is the
  text page's string, such as `profiles.base`, `defaults (local)`, `agents.claude` or `built-in
  default`. An agent lists its resolved defaults the same way. A workflow has `null`.
- `run_options`: one record per line of the text page's run options, in the same order: every run
  option for an agent or profile, the workflow options for a workflow.
- `usage`: the usage line without the `usage:` prefix.

A run option record is:

```json
{
  "flags": ["--model"],
  "metavar": "MODEL",
  "setting": "model",
  "supported": true,
  "description": "Override the profile model."
}
```

`flags` keeps the text order, such as `["-f", "--file"]` or `["--fast", "--no-fast"]`. `metavar`
is null for a switch. `setting` is the profile setting the option overrides, or null. `supported`
is false when the selector's agent lacks the capability, so a run with that option would be
rejected and the text page leaves it out; it is always true for a workflow and on the top-level
page.

`prat help --json` returns `kind: "prat"`, `usage`, `commands` (`{"name", "description"}` for each
management command, in help order) and `run_options` for every run option.

A management command page, such as `prat help list --json`, `prat list --help --json` or `prat help
config init --json`, returns `kind: "command"`, `name` (`list`, `config init`), `description`,
`usage`, `options` and `arguments`. An option is `{"flags", "metavar", "description"}`. An argument
is `{"name", "choices", "description"}`: `choices` lists the accepted values, such as the `prat
list` sections or the `prat completion` shells, and is null when any value is accepted. `prat help
config --json` has one `SUBCOMMAND` argument whose choices are the config commands and whose
`description` is null; each config command has its own page.

Descriptions are the strings the text help prints. Read fields by name: help text can be reworded.
