# Roadmap

Features that were considered and deliberately left out of 1.5.0, each with the situation that
would call for it and what Pratfall does today. They are not scheduled: this page names no dates
and promises no release. Open work items live in the `pratfall` cadet project, not here.

- [Resume a failed workflow](#resume-a-failed-workflow)
- [Nested fan-out](#nested-fan-out)
- [Parameter defaults](#parameter-defaults)
- [Combine several templates](#combine-several-templates)
- [A run-wide concurrency cap](#a-run-wide-concurrency-cap)
- [Per-step overrides](#per-step-overrides)
- [Context for workflows](#context-for-workflows)
- [Extract a workflow's final output](#extract-a-workflows-final-output)
- [Cortex global options before `exec`](#cortex-global-options-before-exec)

## Resume a failed workflow

**Scenario.** A workflow fans 300 modules out over `max_parallel = 8`. Item 140 fails; the first
failure stops new launches, running items finish, and the rest are `skipped`. The user fixes the
cause and wants the 139 finished items kept, not billed again.

**Today.** Pratfall keeps no state between runs. `prat NAME` starts from the first step and runs
every item again. If the failed run used `--json`, its result lists each step's and item's status
and output, but nothing reads it back. To avoid repeating work, split the workflow or feed a
trimmed list to the first step.

**Design notes.** A resumable run and a persistent item queue are the same need: item state kept
across runs. It would need somewhere to store results, a rule for when stored results are stale
(profiles, prompts and inputs changed), and a flag to ask for it. Each step already runs in its own
`prat __step` process ([ADR 0006](decisions/0006-run-workflows-as-one-prat-process-per-step.md)),
which is the natural unit to record.

## Nested fan-out

**Scenario.** A workflow lists packages, then for each package lists its files, then reviews each
file: an `each` over the output of another `each`.

**Today.** The source of an `each` step cannot itself be an `each` step. `prat list` still shows
such a workflow, but a run of it, `prat help NAME` and `prat config validate` fail with
`workflows.NAME.steps[N].each: step 'SOURCE' is itself an each step`. List the files in one step so
the fan-out is a single level, or run a second workflow over the first one's output.

**Design notes.** The open points are how items of the outer step's instances combine into one
list, how labels nest (`## step[label]` and the `[step[label]]` stderr prefix assume one level),
and how `max_parallel` and `max_items` apply across levels.

## Parameter defaults

**Scenario.** A template `Review $file for $focus` is nearly always used with `focus = "bugs"`.
The user wants to write that once and pass `focus` only when it differs.

**Today.** Every `$name` in a template needs a value from a positional `NAME=VALUE` or `--param`.
A missing one fails before launch with `template 'NAME': missing value for parameter(s) focus`. A
template has only a `prompt` field, so a default cannot be declared; put the value in the prompt
text, or pass it in a shell alias.

**Design notes.** `llm` templates take a `defaults:` map; the same shape would fit a template
and a profile prompt.

## Combine several templates

**Scenario.** A user keeps a `review` template and a `terse` style template and wants `-t review
-t terse` to apply both.

**Today.** `-t` can be given more than once and the last one wins: `-t greet -t bye` uses `bye`
without a warning. Write one template per combination, or compose the text in a profile prompt.

**Design notes.** It needs an order, a rule for each template's `$input` (whose input does the
second template wrap?) and a way to merge parameters. None of this has been decided.

## A run-wide concurrency cap

**Scenario.** A workflow has two fan-out steps that run at once, each with `max_parallel = 16`.
An agent's rate limit, or the machine's memory, allows 16 agent processes in total, not 32.

**Today.** `max_parallel` caps the instances of one `each` step; different `each` steps and
ordinary steps run alongside each other, so the total can reach the sum. `parallel = false` runs
one instance or step at a time. To stay under a total, lower each step's `max_parallel`, or make
the steps run in sequence with `after`. Wide fan-outs also need open files; see
[the queue](user/workflows.md#the-queue).

**Design notes.** The name `max_running` was the working title for a workflow-level key. It would
count running steps and items together and apply on top of each step's own `max_parallel`.

## Per-step overrides

**Scenario.** A user wants to try one step of the `audit` workflow on a cheaper model for one run,
for example `--model summarize=haiku`, without editing the config.

**Today.** Run flags other than the [allowed ones](user/workflows.md#allowed-flags) are refused
with exit 2 before anything runs, and the message names the profile key to set. `prat audit
--model haiku` fails with `--model is not supported for workflows; set model in the step profiles
(prat help audit lists them)`. Edit the step's profile, or point the step at another profile.

**Design notes.** A run-wide value has no single meaning across agents, so applying one flag to
every step is ruled out by [ADR 0007](decisions/0007-add-a-public-flag-only-for-a-shared-value.md).
The remaining shape is a `STEP=VALUE` grammar like Snakemake's `--set-resources`, which names the
step explicitly.

## Context for workflows

**Scenario.** A user reviews a diff with a fixed `review` workflow: `git diff | prat review
--context -`.

**Today.** `--context` is refused for workflows with `--context is not supported for workflows;
pass the material as the workflow's input with -f`. Put the material in the input with `-f -`:
`cat notes.md - | prat review -f -`, where `-` is stdin and the first step receives both.

**Design notes.** The open point is which step receives the context: the first, or one named on
the command line.

## Extract a workflow's final output

**Scenario.** A workflow's last step writes a script inside a fenced block, and the user wants
only the code, as `prat -x` gives for a single run.

**Today.** `-x` and `--extract` are refused for workflows with `-x is not supported for
workflows`. The workflow's stdout is the final steps' output joined under `## step` headings, so
extract the block from it with a tool of your own.

**Design notes.** The extraction rules would have to say which step's output they apply to when
several end the workflow.

## Cortex global options before `exec`

**Scenario.** A user runs Cortex Code with a model, effort or turn limit, or with
`--connection` after `--`. Pratfall puts those options before `exec`.

**Today.** Pratfall builds `cortex [--model M] [--effort E] [--max-turns N] [native args…] exec
--file -`, because the 1.1.78 CLI reference puts global options before `exec`
([Cortex reference](reference/cortex.md)). A static reading of the Cortex 1.2.41 parser suggests
that `exec` is recognised only as the first argument, in which case any option before it would
fail. No installed Cortex was available to check which holds.

**To settle it.** With an installed Cortex, run `cortex --version`, then a global flag before and
after `exec` together with `--help` or another flag that exits before inference, and compare. No
paid run is needed. Until then the adapter stays as documented in the
[Cortex reference](reference/cortex.md) and [agents](user/agents.md#cortex-code).
