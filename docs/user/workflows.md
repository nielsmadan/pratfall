# Workflows

A workflow is a named set of profile steps. Pratfall runs each step as its own `prat` invocation,
passes outputs downstream, and runs independent steps in parallel. Define workflows globally or in
a project's `.pratfile`.

- [Define a workflow](#define-a-workflow)
- [Order and input](#order-and-input)
- [Join and bind outputs](#join-and-bind-outputs)
- [Fan out over items](#fan-out-over-items)
- [Fill parameters](#fill-parameters)
- [Parallelism and the working directory](#parallelism-and-the-working-directory)
- [Failure and interruption](#failure-and-interruption)
- [Output and JSON](#output-and-json)
- [Preview a workflow](#preview-a-workflow)
- [Allowed flags](#allowed-flags)
- [Configuration changes during a run](#configuration-changes-during-a-run)

## Define a workflow

```toml
version = 1

[profiles.draft]
agent = "claude"
prompt = "Write a short summary of $topic."

[profiles.critique]
agent = "codex"
prompt = "List factual errors in the text above."

[profiles.polish]
agent = "gemini"
prompt = "Rewrite the text above for clarity."

[profiles.merge]
agent = "claude"
prompt = "Combine the critique and the rewrite into one final text."

[workflows.write]
steps = [
  { name = "draft", profile = "draft" },
  { name = "critique", profile = "critique" },
  { name = "polish", profile = "polish", after = ["draft"] },
  { name = "merge", profile = "merge", after = ["critique", "polish"] },
]
```

```sh
prat write "tide pools"
prat list workflows
prat help write
```

Each step names a profile, so a step's prompt is that
[profile's own prompt](profiles.md#give-a-profile-its-own-prompt); `-t` is not supported for
workflows.

`[workflows.NAME]` takes `steps`, a nonempty array of step tables, and `parallel`, a boolean that
defaults to `true`. A step takes:

| Key | Meaning |
| --- | --- |
| `name` | Required. Letters, digits, underscores or hyphens, starting with a letter; unique within the workflow. |
| `profile` | Required. A profile or built-in agent selector. A workflow cannot be a step. |
| `after` | Names of steps declared earlier that must succeed first. Defaults to the previous step, or none for the first step. `after = []` makes a root step. |
| `input` | `"none"` starts the step without upstream input. Any other value is rejected. |
| `bind` | A table mapping a prompt parameter of the step's profile to an ancestor step whose output fills it. |
| `each` | Name of an ancestor step whose output is split into items; the step runs once per item. See [fan out over items](#fan-out-over-items). |
| `split` | With `each`: `"lines"` (the default) or `"json"`. |
| `as` | With `each`: a prompt parameter of the step's profile that receives the item. |
| `max_parallel` | With `each`: how many instances run at once, 1 to 64, or `"all"` for 64. Defaults to 4. |
| `max_items` | With `each`: the most items the step may run, 1 to 4096. Defaults to 4096. |
| `overflow` | With `each`: `"error"` (the default) fails the step when there are more than `max_items` items; `"truncate"` runs the first `max_items` and drops the rest. |

A workflow name follows the profile rules: letters, digits, underscores or hyphens. It cannot equal
a profile name, a built-in agent name or alias, or a management command, such as `list`.
A local workflow replaces a global one of the same name. Running it prints a warning on stderr for
the replaced workflow and for each replaced profile its steps use, as for profiles.
A step table that is malformed (a bad or duplicate step name, an `after` that names no earlier
step, a missing `profile`, an unknown key, a value out of range, or an `each` option without
`each`) fails every command, like any malformed config. A problem that depends on other
definitions fails only a run of that workflow: an unknown or broken step profile, a `bind` or
`each` source that is not an ancestor, an `as` that is not a parameter of the profile or is also
bound, and a step with no prompt and `input = "none"`. `prat config validate` reports each of
those without launching an agent. For an `each` step it also checks that the source is an ancestor and not
itself an `each` step, that `as` is a prompt parameter of the profile and not in `bind`, and that
`input = "none"` comes with `as`. `prat list workflows` lists each workflow's step names,
parameters and FROM (`global`, `local`, or `local, replaces global`), and `prat list workflows
--json` returns every field. `prat help NAME` shows one row per step with its PROFILE, AFTER and
OPTIONS: `input=none`, `bind=PARAM:STEP`, and for an `each` step `each=SOURCE`, plus `split=json`,
`as=NAME`, `max_parallel=N`, `max_items=N` and `overflow=truncate` when they differ from the
defaults.

## Order and input

A step starts once every step in its `after` list has succeeded. Because `after` defaults to the
previous step, a workflow without `after` keys is a chain.

A step's input is the output of its `after` steps. It is the step's base prompt, so it fills
`$input` in the profile's prompt, or follows the prompt after two newlines when there is none, as
for [templates](running.md#apply-a-template). A root step without `input = "none"` takes the workflow's
own input, which is a quoted prompt after the name (when the workflow has no parameters),
`--prompt`, `--file` or redirected stdin. A workflow in which no step takes that input rejects it
with "takes no input", naming what was given: `workflow 'NAME' takes no input; got --prompt`.

## Join and bind outputs

A step with several `after` steps receives their non-empty outputs, in `after` order. With one
non-empty output the text is passed unchanged. With several, each is introduced by a heading with
the step name:

```text
## critique

...critique output...

## polish

...polish output...
```

One trailing newline is removed from each output, and empty or whitespace-only outputs are
dropped. A step that
receives no input and has no prompt fails with `invalid_arguments` before it launches.

`bind` passes an ancestor's output as a named parameter instead of as input. Bound parameters are
removed from the workflow's own parameters, and the bound step is left out of the step's joined
input. A bound output with one trailing newline removed fills the parameter literally. Binding to an
empty output fails the step with `invalid_arguments`, as does an input plus bound values over the
largest `max_prompt` among the workflow's steps. Each step then checks its own agent's [prompt limit](running.md#supply-a-prompt) at launch,
so a step on an agent that takes the prompt as an argument fails above its argument limit and a
step whose profile sets a smaller `max_prompt` fails above that.

```toml
{ name = "check", profile = "verify", after = ["clean", "pack"], bind = { report = "pack" } }
```

## Fan out over items

`each` runs a step once per item of an ancestor step's output. The source can be any ancestor, not
only a step in `after`, but it cannot itself be an `each` step. `split`, `as`, `max_parallel`,
`max_items` and `overflow` are rejected without `each`.

```toml
[workflows.review-files]
steps = [
  { name = "list", profile = "file-lister" },
  { name = "review", profile = "review-one", each = "list", as = "file", max_parallel = 2 },
]
```

Here `list` prints one path per line and `review` runs once per path, with the path filling
`$file` in the `review-one` prompt, two at a time.

### Split the output

With `split = "lines"`, the default, each line of the source output is an item. Lines are
stripped, and empty lines are dropped.

With `split = "json"` the source must produce a JSON array. Pratfall uses the source's
[structured output](json.md#run-results) when that is an array; otherwise it parses the output
text, and then the content of its first fenced code block. Anything else fails the `each` step
with `invalid_arguments`, as does a document containing `NaN`, `Infinity` or `-Infinity`. Each
element becomes one item:

- a string is used as is, and an empty or whitespace-only string is dropped;
- `null` is dropped;
- an array or object becomes compact JSON text, with non-ASCII characters kept;
- a number or boolean becomes its JSON serialization (`1e2` becomes `100.0`).

An empty list is not a failure: the step succeeds with empty output and no instances, and a step
after it that has no other input is handled as for any empty upstream output.

### Limit the items

Items are counted after empty and `null` ones are dropped. `max_items` sets how many the step may
run, 4096 at most and by default. With `overflow = "error"`, the default, a longer list fails the
`each` step with `invalid_arguments` before any instance launches: `output of step 'SOURCE' has N
items, more than the M item limit`.

With `overflow = "truncate"`, the first `max_items` items run and the rest are dropped. Pratfall
writes one line to stderr when it cuts the list:

```text
prat: workflow 'review-files' step 'review': running the first 20 of 57 items
```

The stderr line is a best-effort notice and can be lost when stderr is blocked. The step's JSON entry
reports the number of dropped items as [`dropped`](json.md#workflow-results), and that field is the
record.
Dropped items get no instance and no `items` entry.

```toml
{ name = "review", profile = "review-one", each = "list", as = "file",
  max_parallel = "all", max_items = 20, overflow = "truncate" }
```

### What an instance receives

By default the item is the instance's input, so it fills `$input` or follows the prompt as for any
[step input](#order-and-input). With `as`, the item fills the named prompt parameter instead. That
parameter is removed from the workflow's own parameters, as for `bind`, and cannot also appear in
`bind`. The instance's input is then the joined output of its other `after` steps, without the
`each` source.

Because the item is the only input without `as`, `input = "none"` on an `each` step needs `as`.
An instance with no prompt and no input, or whose input, item and bound values exceed the largest
`max_prompt` among the workflow's steps, fails with `invalid_arguments`; its agent's own prompt limit also applies at launch.

### Labels and joined output

Each item has a label for diagnostics and results. An item that is unique in the list, at most 80
characters, and free of control characters (so a single line) is its own label. Any other item,
including a duplicate or one that looks like `#3`, is labeled `#N` with its 1-based position, so
labels are unique. Stderr relayed from an instance is prefixed `[STEP LABEL] `, such as
`[review src/app.py] `.

The `each` step's output joins its instances' outputs in item order by the
[usual rules](#join-and-bind-outputs), with `## STEP[LABEL]` headings when more than one output is
non-empty. Usage, cost and duration are summed over the instances. If the joined output exceeds
64 MiB, the step fails with `stdout_limit_exceeded`.

### The queue

At most `max_parallel` instances of an `each` step run at once, 4 by default and 1 to 64 (`"all"`
means 64); the rest wait and start in item order as slots free up. Different `each` steps and
ordinary steps run alongside each other as for other steps. With `parallel = false`, one instance
or step runs at a time, whatever `max_parallel` says: the workflow runs the next ready step in
declared order, and within an `each` step the next item.

Each running step holds two pipes in the workflow process, so wide fan-outs need open files. While
a workflow runs, Pratfall raises its own soft open-file limit to the hard limit (on macOS, at most
`kern.maxfilesperproc`); `--dry-run` leaves it alone. Each step process and its agent run with the
limit Pratfall started with. If the hard limit is too low, the step that cannot start fails with
`too many open files (limit N); lower max_parallel or raise the limit with ulimit -n`.

### Failed and interrupted items

The first failed instance stops new launches across the workflow, as for a failed step. Instances
already running finish. The `each` step reports the failed instance's status and exit code, with
the error `item 'LABEL': MESSAGE`, and the workflow error reads `step 'NAME': item 'LABEL':
MESSAGE`. Items that never started are listed with `status: "skipped"`.

An `each` step that is cut short by another step's failure, with none of its own instances failed,
is skipped, not failed. If an instance of the `each` step was running when the workflow was
interrupted, the step is interrupted; otherwise it is skipped. See
[workflow results](json.md#workflow-results) for how each case is reported.

## Fill parameters

The workflow's parameters are the prompt parameters of its steps' profiles, minus any step's `bind`
and any `each` step's `as`, in order of first appearance. A name used by several steps is one
parameter and fills all of them. Words after the workflow name and `--param NAME=VALUE` fill
parameters exactly as for
a [profile prompt](running.md#fill-prompt-parameters). Missing, unknown and repeated
parameters fail before any step starts. A step whose agent selector has no profile prompt takes no parameters.

## Parallelism and the working directory

With `parallel = true`, every step whose `after` steps have succeeded starts at once, and
children are launched in declared order. With `parallel = false`, one step runs at a time, in
declared order among the ready steps.

Parallel steps share one working directory. Two steps that edit files can overwrite each other's
changes, and Pratfall does not detect it. Run editing steps in sequence, limit parallel steps to
read-only tools with each agent's native flags in `native_args`, or select separate trees with each
profile's own settings.

## Failure and interruption

Before the first launch, Pratfall prepares every step the way the step's own run will, with a
marker such as `<output of STEP>` in place of output that does not exist yet: the profile resolves,
the agent supports its controls and native arguments, the schema, instruction, attachment and
`add_dirs` paths can be read, the profile's `env` variables are set and do not clash with the ones
Pratfall sets for the agent, an OpenRouter key is present for `provider = "openrouter"`, a step
without a prompt receives input, and the agent's executable is found on the `PATH` the step will run
with, the profile's `env` included. For OpenCode this runs its `opencode --version` probe, as a
single run does. An `each` step is checked once, not per item. Every failing step prints one line,
in step order, and nothing launches:

```text
prat: workflow 'audit' cannot start: step 'summarize': executable 'gemini' was not found
```

The exit code is the first problem's: 127 for a missing executable, 126 for one that cannot be
executed, 2 for a usage or config problem. With `--json`, every step is `skipped` and `problems`
lists each failing step; see [workflow results](json.md#workflow-results). A step whose prompt
holds a marker (upstream output, a `bind` value or an `each` item) is size-checked in advance with
each marker counted as zero bytes, since the real text is not known yet: a prompt template that
alone exceeds the step's limit cannot start, and its own run checks the real prompt at launch.
Agent login is not checked in advance either.
A step whose executable disappears after the check still fails when it launches.

The first failed step stops new launches. Steps already running finish normally, and steps that
never started are reported as `skipped`. The workflow reports the first failed step's status and
exit code, and its error is `step 'NAME': MESSAGE`. There is no retry and no fallback, as for a
single run.

The failure is not saved: Pratfall keeps no state between runs and cannot resume a workflow. After
fixing the cause, run it again from the start; every step runs again, including those that
finished. If the failed run used `--json`, its result lists the steps and items that finished, with
their outputs; read it before you rerun.

The JSON results returned by all steps and instances of one workflow share a 64 MiB budget. The
step or instance whose result crosses it fails with `stdout_limit_exceeded`, which stops new
launches like any failure. Because the budget is shared, a large `each` step cannot keep growing
Pratfall's memory or the workflow result with every instance.

`--timeout` applies to each step, not to the workflow. A step that is still running after its
timeout plus twice the termination grace plus 10 seconds is torn down and reported as `timeout`.
`--timeout none` (or `0`) gives each step no deadline and no backstop.

SIGINT, SIGTERM and SIGHUP stop the workflow. Pratfall forwards the signal to each running step
(SIGHUP as SIGTERM), starts no further step, and exits with `128 + signal` and status `interrupted`.
A signal that was already ignored when `prat` started stays ignored, so `nohup prat NAME` survives a
hangup. If the workflow process dies without cleaning up, its steps notice the parent has gone and
terminate themselves.

## Output and JSON

Text mode writes the combined output of the final steps, the steps no other step comes after, to
stdout, joined as above when there are several. If that joined output exceeds 64 MiB, the
workflow fails with `stdout_limit_exceeded` and the error `final output: joined output exceeds the
67108864 byte limit`. On failure stdout is empty and one line goes to stderr:

```text
prat: workflow 'write' failed at step 'critique': Codex exited with status 3 after 2.4s
```

The line names the agent's status and any failure it reported in its output, not its stderr
again: each step's stderr is relayed to Pratfall's stderr one line at a time with a `[STEP] `
prefix. When Pratfall's stderr is a terminal, or with `--progress`, this includes each step's launch
and closing lines, such as `[draft] prat: launching Claude Code`; otherwise only the agents' own
stderr and error messages are relayed.
Very long lines are split at 64 KiB. When stderr is blocked, relayed lines wait in memory, up to
2 MiB, rather than delaying the run; once the last step has exited, Pratfall waits up to a second
for the reader. Lines that still do not fit are dropped, and stderr ends with
`prat: stderr output truncated; the reader did not keep up`.

`--json` writes one object with a `steps` array holding every declared step's result, with
`status: "skipped"` for steps that never ran. See [workflow results](json.md#workflow-results)
for the fields. Usage and cost are the sums of the steps that report them.

## Preview a workflow

`--dry-run` resolves parameters and prints, for each step, a line with its profile, `after`, input
mode, bindings and the parameters it receives, followed by the block that `prat PROFILE --dry-run`
would print for that step: `command:`, `env:` and `schema:` when they apply, `cwd:`, `timeout:`,
`max_prompt:`, `fast:`, `stdin:` and, for an agent that reads stdin, `prompt:` with the prompt text.
The block is indented two spaces and the prompt four, with a blank line between steps. No agent is
launched; an OpenCode step still runs `opencode --version`, as a single dry run does.

Output that does not exist yet appears as a marker: `<output of STEP>` for an upstream step's
output, including a `bind` value, and `<item of STEP>` for an `each` item. A step that comes after
several steps shows the real join, with a `## STEP` heading and a marker for each one, as if every
upstream output were non-empty. Parameters are filled with their values, a first step gets the
real input, and a step with `input = "none"` gets none. An `each` step is shown once, with the item
marker, and its line shows the same `each` options as `prat help NAME`: `each=` always, and
`split=`, `as=`, `max_parallel=`, `max_items=` and `overflow=truncate` when they differ from the
defaults:

```sh
prat write "tide pools" --dry-run
```

```text
draft: profile=draft after=none input=upstream parameters=topic="tide pools"
  command: claude -p --output-format json
  cwd: /home/u/repo
  timeout: 3600s
  max_prompt: 4 MiB (built-in default)
  fast: native
  stdin: 36 bytes
  prompt:
    Write a short summary of tide pools.

critique: profile=critique after=draft input=upstream
  command: codex exec --json -
  cwd: /home/u/repo
  timeout: 3600s
  max_prompt: 4 MiB (built-in default)
  fast: native
  stdin: 57 bytes
  prompt:
    List factual errors in the text above.

    <output of draft>

polish: profile=polish after=draft input=upstream
  command: gemini --output-format json '--prompt=Rewrite the text above for clarity.

  <output of draft>'
  cwd: /home/u/repo
  timeout: 3600s
  max_prompt: 1 MiB (Gemini takes the prompt as an argument)
  fast: native
  stdin: 0 bytes

merge: profile=merge after=critique,polish input=upstream
  command: claude -p --output-format json
  cwd: /home/u/repo
  timeout: 3600s
  max_prompt: 4 MiB (built-in default)
  fast: native
  stdin: 123 bytes
  prompt:
    Combine the critique and the rewrite into one final text.

    ## critique

    <output of critique>

    ## polish

    <output of polish>
```

Before a real run, and for `--dry-run`, Pratfall checks the flags, the parameters, each step's
timeout, the working directory and the base input, then runs the [checks before the first
launch](#failure-and-interruption) on every step; the preview prints only when they pass. A dry
run that passes means the real run would launch its first step. It does not check that an agent is
authenticated or that real outputs will fit a step's prompt limit, since the markers stand in for
them; those fail when the step runs.

## Allowed flags

A workflow accepts `--param`, `-f`/`--file`, `--prompt`, `--config`, `--cwd`, `--timeout`,
`--json`, `--dry-run`, `--progress`, `--trace`, `--notify` and `--no-notify`. `--config`, `--cwd`,
`--timeout`, `--progress` and `--trace` are passed to every step.

Every other flag, and native arguments after `--`, fails with exit 2 before any step runs. The
message says where the setting belongs:

- An agent control (`--model`, `--effort`, `--fast`/`--no-fast`, `--provider`, `--session-id`,
  `--max-budget-usd`, `--max-turns`, `--schema`, `--instructions`, `--instructions-file`,
  `--add-dir`, `--attachment`, `-t`/`--template`, or `--`) belongs in the step profiles: `--model
  is not supported for workflows; set model in the step profiles (prat help NAME lists them)`. The
  key is the profile key: `add_dirs` for `--add-dir`, `prompt` for `-t`, `native_args` for `--`. With
  `--config PATH`, the help command includes it.
- `--context` reads `pass the material as the workflow's input with -f`. To add material to the
  input, concatenate it and read stdin: `cat notes.md - | prat review -f -`.
- `-e`/`--edit` reads `write the input to a file and pass it with -f`.
- `-x`/`--extract` is refused without a hint.

`--json` carries the same message in its error.

A refused flag is reported before its value is checked, so `prat review --max-turns abc` gets the
refusal rather than a number error. A malformed value of an allowed flag, such as `--timeout abc`,
fails in the argument parser before Pratfall knows the selector is a workflow, so its JSON error has
the [plain run shape](json.md#run-results) rather than the workflow shape.

The completion notification, when enabled, names the workflow and fires once when it ends; steps
never notify themselves.

With [`PRATFALL_RUN_LOG`](running.md#log-every-run) set, each executed step appends its own line to
the run log; skipped steps and the workflow itself add none.

## Configuration changes during a run

Each step is a fresh `prat` process that loads configuration from disk when it starts. Editing
the global config while a workflow runs changes steps that have not started yet. The local file
(`.pratfile` or `--config PATH`) is pinned to the SHA-256 digest seen at launch: if a step's agent
or anything else rewrites it, every later step fails with `invalid_config`, so a step cannot plant
a command for the next one. The step reports `local config changed since the workflow started`.
This pin is independent of [directory trust](profiles.md#trust-a-pratfile): edits keep a trusted
`.pratfile` loadable between runs, but never within one.
Parameters, timeouts and the step list were resolved at launch and do not change.
