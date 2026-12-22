# 0013 — Validate every workflow step before launching any

**Status:** accepted

**Recorded:** 2026-12-22

## Context

A workflow `audit` runs `list` on Claude and then `summarize` on a profile that uses Gemini, which
is not installed. `prat audit --dry-run` exits 0. `prat audit` runs and bills `list`, then fails
with `executable 'gemini' was not found` and exit 127. The same happens with a missing schema file
on the second step's profile: the single run `prat typed` fails before launching, but the workflow
pays for the first step first.

A second user runs a workflow of 64 modules fanned out over two `each` steps at `max_parallel = 64`
from a macOS terminal, where the open-file soft limit is 256. The run fails after more than a
hundred billed items with `[Errno 24] Too many open files`.

A third user types `prat audit --model haiku`, or `git diff | prat review --context -`, and gets
`--model is not supported for workflows`, with no hint where the setting belongs.

## Decision

Ruled in the 1.5.0 release review (S-61, S-62, S-63); shipped in 1.4.0, except the size check
of a step whose prompt holds a marker, which shipped in 1.5.0.

**Pre-flight every step.** Before the first launch, the workflow parent prepares each step through
the single-run path: the profile, control support for the step's agent, the schema, instructions,
attachment and add-dir paths, and the agent's executable resolving on the `PATH` the step will run
with, profile `env` included. An `each` step is checked once, not per item. Login is not checked.
A step without upstream input is size-checked with its real prompt; a step whose prompt holds
upstream output, a `bind` value or an `each` item is checked with each marker counted as zero
bytes, and again with the real prompt when it launches. Every failing step gets one stderr line, in
step order: `prat: workflow 'audit' cannot start: step 'summarize': executable 'gemini'
was not found`. The exit code is the first problem's, nothing launches, and stdout is empty. With
`--json` the result has every step `skipped` and a `problems` list. `--dry-run` runs the same
checks and prints the step lines only when they pass. A single run's `--dry-run` also checks that
the executable resolves, so a dry-run that passes means the run would launch. The launch still
handles an executable that vanishes in between.

**Raise the open-file soft limit for workflows only.** A real workflow run raises its soft
`RLIMIT_NOFILE` to the hard limit, capped on macOS at `kern.maxfilesperproc`, and ignores a failure
to raise it. Each step child and each agent runs with the soft limit Pratfall started with,
restored from an internal variable that is removed before the agent starts, so an agent's behaviour
is unchanged. Single runs and `--dry-run` are untouched. When a step still cannot start for lack of
descriptors, the message reads `too many open files (limit N); lower max_parallel or raise the
limit with ulimit -n`.

**Refuse run flags with the profile-key hint.** The allowed run flags stay as listed in the
[workflow guide](../user/workflows.md#allowed-flags); anything else exits 2 before anything runs.
The message names where the setting belongs: `--model` gives `--model is not supported for
workflows; set model in the step profiles (prat help audit lists them)`. `--context` and `-e` point
to passing the material as the workflow's input with `-f`; `-x` is a plain refusal.

## Rejected alternatives

- **Leave a single run's `--dry-run` unchanged.** A workflow dry-run and a single dry-run would
  mean different things.
- **Check only on `--dry-run`.** A real run would still pay for the first steps before failing.
- **Document the late failure.** The checks are a `PATH` lookup and a few file checks per step, and
  a late failure costs every paid step before it.
- **A run-wide `max_running` cap with a default of about 32.** It adds a key without a user scenario
  that needs it, and silently slows runs that work today.
- **Throttle automatically from the computed limit.** It rarely applies and silently reduces
  parallelism.
- **Improve only the message.** It leaves a failing workflow that would run with a higher limit.
- **Apply a run flag to every step, or add per-step overrides now.** Steps can use different agents,
  so one value has no single meaning
  ([ADR 0007](0007-add-a-public-flag-only-for-a-shared-value.md)), and per-step overrides are new
  grammar without a user scenario that needs it.

## Consequences

- A missing agent, a bad schema or a bad path costs nothing; the user fixes every reported problem
  and reruns.
- Pre-flight adds `opencode --version` to a workflow with an OpenCode step, and a first step's real
  prompt is size-checked; neither runs an agent.
- A very wide fan-out works on a default macOS terminal; a low hard limit still fails with the
  actionable message.
- Once steps launch, the first failure stops new launches and running steps finish, as the
  [workflow guide](../user/workflows.md#failure-and-interruption) describes, with no retry
  ([ADR 0006](0006-run-workflows-as-one-prat-process-per-step.md)).
- A run-wide concurrency cap, per-step overrides, `--context` for workflows and `-x` on a
  workflow's final output stay deferred and are listed in the roadmap.
