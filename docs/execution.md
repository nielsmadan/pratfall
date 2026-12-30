# Execution and adapters

Pratfall resolves one prompt, runs one native agent or a workflow of agent steps, and produces
one normalized result per agent run. Native protocol evidence and version-specific quirks live in
the [agent references](reference/overview.md).

- [Dispatch boundary](#dispatch-boundary)
- [Workflow orchestration](#workflow-orchestration)
- [Bounded output](#bounded-output)
- [Completion and accounting](#completion-and-accounting)
- [Deadline, cleanup and diagnostics](#deadline-cleanup-and-diagnostics)
- [Extending an adapter](#extending-an-adapter)
- [Test isolation and evidence](#test-isolation-and-evidence)

## Dispatch boundary

- The CLI is a package: [parsing.py](../src/pratfall/cli/parsing.py) turns argv into a run or a
  management command, [dispatch.py](../src/pratfall/cli/dispatch.py) owns run and management
  dispatch, [doctor.py](../src/pratfall/cli/doctor.py) owns the inventory, version probes and the
  doctor report, which takes its config check from dispatch,
  [listing.py](../src/pratfall/cli/listing.py) builds the `prat list` sections and the selector
  help pages, text and JSON, from the same records, and
  [presentation.py](../src/pratfall/cli/presentation.py) owns diagnostics writers, stdout
  emission and the shared error-guard helpers.
  [workflow_run.py](../src/pratfall/cli/workflow_run.py) prepares and reports workflow runs, and the
  internal `__step` entry in [cli/__init__.py](../src/pratfall/cli/__init__.py) runs one workflow
  step, intercepted beside the completion callback.
  [shell_completion.py](../src/pratfall/cli/shell_completion.py) owns the bash, zsh and fish
  scripts and the hidden `prat __complete WORD…` callback they run on every Tab. The callback is
  intercepted before management or run parsing, reads config only for profile, template and
  workflow names and a workflow's parameters, never reaches adapters or the runner, and always
  exits 0 with a mode line (`words`, `files` or `dirs`) followed by `word<TAB>description`
  candidates.
  [dispatch.py](../src/pratfall/cli/dispatch.py) validates configuration, selected
  native options, and the child working directory before acquiring the prompt.
  [config.py](../src/pratfall/config.py) merges
  the global file with the nearest `.pratfile` in the invocation directory or a parent, or the
  local file selected by `--config`. Each file is read once as a regular file of at most
  `CONFIG_BYTES`; only the local config's exact bytes are hashed into `local_digest`. An
  automatically discovered `.pratfile` loads only when `_foreign_owner` confirms it is owned by
  the current user or root and [local_trust.py](../src/pratfall/local_trust.py) finds the real
  path of its directory, or of a directory above it, in the trust store written by `prat trust`
  (`trust_directory` refuses shared-writable or foreign-owned directories); otherwise loading
  fails, except in shell completion, which skips it. Local profiles replace global profiles by
  name. A profile naming a parent with
  `extends` is flattened once after that merge, so a `.pratfile` child can extend a base defined
  in the global config; chains resolve nearest-ancestor-first and a cycle is an error. Invocation
  options override profile options, the profile's inherited options, local defaults, global
  defaults, and built-in defaults. A profile or workflow that fails to resolve is recorded in
  `Config.blocked` with its error instead of failing the load; the error is raised only when a
  command selects that name, while `config validate` and `doctor` report every entry. Command
  paths, profile fields, and inherited defaults retain their defining file's location. An explicit
  `--config` aliasing the global file loads once through that selected local path, preserving its
  command base; a discovered `.pratfile` aliasing the global file keeps the global path's base.
  The CLI selects one diagnostics writer per invocation and sends a warning (a note in
  `config validate`) that a local profile, workflow or template replaces a global one through it,
  only on runs that use that name, before reading the prompt or launching an agent.
- [instructions.py](../src/pratfall/instructions.py) validates instruction text and reads only the
  selected winning instruction file through the bounded regular-file reader in `prompt_input`.
  Config keeps immutable declarative text/path options and grouped provenance; dispatch prepares
  a selected copy after capability/native checks and before prompt acquisition. All adapters use
  literal argv text, and Codex's TOML string encoding preserves non-BMP Unicode and escapes DEL.
- [prompt_templates.py](../src/pratfall/prompt_templates.py) validates the restricted dollar
  placeholder syntax at config load and renders after base prompt acquisition. Template definitions
  retain their source files in immutable config records. Expansion size is checked before repeated
  substitution; rendered prompts use the selected agent's prompt limit. Unknown template names
  fail before input acquisition, while selected templates may supply the task without a base
  prompt.
  Any identifier other than `input` is a named parameter. Dispatch binds positional words and
  `--param` values to the active template (`-t`, else the profile `prompt`) before input
  acquisition, so binding errors precede any stdin read; `template_parameters` scans placeholders
  once in linear time. The binder applies the one-prompt check to positional words after config
  and selector resolution, suggesting the quoted words; duplicate `--file`/`--prompt` sources
  still fail in the parser. Empty-input errors name their source. Substituted values are not
  re-expanded.
- [prompt_input.py](../src/pratfall/prompt_input.py) reads invocation-relative regular files
  nonblocking under the shared input signal handlers. Context files are prepended after template
  rendering, preserving order, duplicate paths and content bytes. JSON-quoted label and separator
  space is reserved before any context files are read; each read uses the remaining aggregate
  budget of the agent's prompt limit and final assembly stays within that bound. Each adapter
  declares `prompt_delivery` (`stdin` or `argument`) in the registry, and an argument adapter the
  `prompt_prefix` its module joins to the prompt in that argument; dispatch maps them to the
  resolved `max_prompt`, or the smaller of that and the argument limit for the platform the CLI
  passes in, less the prefix on Linux, once the selector resolves, before any input is read.
  Regular files are sized with `fstat` before reading, so an oversized file is reported with its
  size and never read.
  `--context -` reads stdin as one of those blocks under the same budget; an explicit prompt source
  never reads or inspects stdin. Preserve filesystem resolution of `..` through directory symlinks:
  lexical normalization such as `abspath` can select a different file.
- [prompt_editor.py](../src/pratfall/prompt_editor.py) edits the fully composed draft only when
  requested. It uses a private temporary directory and Markdown file, reopens the saved path for
  bounded validation, and runs the configured editor with argv in the invocation directory.
  The editor gets `/dev/tty` for all streams and a process group in the current session. Foreground
  ownership transfers in a small Python launcher before it executes the editor, under scoped
  SIGTTOU suppression. Later SIGTTIN/SIGTTOU stops resume under the same owned foreground group,
  and SIGTSTP/SIGSTOP job-control suspension restores foreground ownership and suspends Pratfall
  until resumed.
  Foreground ownership, terminal attributes and handlers restore on every exit. Editor interruption
  and descendant cleanup use bounded TERM/KILL escalation before the native agent deadline begins.
  Cleanup removes the entire temporary directory, including atomic-save sidecars, and terminates
  owned descendants even after a successful edit. Keeping the editor in the current session lets
  it use the controlling terminal; the native runner's new-session strategy cannot be reused here.
- [option_paths.py](../src/pratfall/option_paths.py) resolves declarative path origins from their
  defining config file or invocation directory without filesystem reads or lexical `..`
  normalization. Dispatch then prepares selected directories and attachments as canonical targets
  before native validation and prompt acquisition, preserving symlink/`..` traversal even with
  native lexical path normalization. Adapter validation owns native delimiter restrictions and
  marks option-specific errors so diagnostics retain the winning setting's provenance.
  Attachments use a regular-file stat, nonblocking open, descriptor type check and a one-byte read.
  Binary payloads remain native-read files, without copying or applying the UTF-8 prompt limit.
  They may change after preparation; only instruction files are read into immutable prompt data.
- [catalog.py](../src/pratfall/catalog.py) holds immutable capabilities, not provider model lists.
  [`Adapter`](../src/pratfall/adapters/registry.py) is the adapter assembly point: command
  builder, one validator over the resolved profile, and exactly one of a whole-document decoder or
  an incremental consumer factory. The registry synthesizes the whole-document path for consumer
  adapters, so each agent has a single decode path rather than a precedence rule.
- [schema.py](../src/pratfall/schema.py) reads the winning schema as bounded strict JSON before
  prompt acquisition. `Options.schema` remains the source path; `PreparedSchema` carries the
  validated document and optional private snapshot path. Inline transports need no temporary file.
  File snapshots contain the validated original bytes, remain alive through execution and decode,
  and are context-managed on every exit. Preview output substitutes a transport label for the
  temporary filename. Native dialect validation belongs to the agent, with adapter-owned root
  restrictions only where verified. No full schema validator or network `$ref` access is added.
  `Adapter.for_schema()` binds optional schema decoder/consumer implementations once, retaining the
  same direct, convenience and incremental seams and leaving the runner schema-neutral.
  Codex and Qwen use private file snapshots. Their schema JSONL consumers parse records with strict
  JSON validation; ordinary protocol parsing stays compatible. They also override more than the
  parser: Codex's handles `turn.started`, `turn.completed` and `item.completed` itself, and Qwen's
  overrides its text, success and result handling, so a change to either adapter's turn handling
  belongs in both of its consumers. Schema events
  allow two additional envelope containers, while answers independently retain the 64-container
  limit. Configured consumer numeric widths apply to event literals and Codex's answer JSON.
  Codex replaces the last valid structured partial without joining turns; the last completed
  message and successful turn govern completion. Qwen retains only success `structured_result`
  answers and keeps root-model/final-result accounting.
- [`run`](../src/pratfall/runner.py) owns POSIX process lifecycle and passes bytes to a
  schema-neutral consumer. Adapters own native protocol transitions; they do not manage processes.
  Its result carries either a `RawCapture` of complete stdout or a `ConsumedCapture` of the
  consumer's decoded output, so the selected capture mode is a type distinction rather than an
  empty-stdout sentinel.
- [`normalize`](../src/pratfall/output.py) selects status and exit code while retaining decoded
  output and accounting. The requested model remains distinct from models reported by the agent.
  [codes.py](../src/pratfall/codes.py) owns the public `Code` vocabulary and the fixed code-to-exit
  mapping. codes.py also maps a native exit status and names signals; `normalize` chooses among
  interruption, timeout, signal and native exit.
  Extraction changes only `NormalizedResult.output` after normalization and before serialization;
  failed runs retain their status, exit code, accounting and raw trace. `validation_error()`
  delegates to `result_dict()`, so success and validation envelopes share one payload constructor.
- [notify.py](../src/pratfall/notify.py) is pure: terminal detection, sequence encoding and gating
  take `Options` and an `env`/status snapshot and return data, with no I/O. `send` is the one edge
  function, writing the encoded payload to `/dev/tty` under scoped `SIGTTOU` suppression; it never
  writes stdout or stderr and swallows `OSError`. Dispatch calls it after the normalized result has
  already reached stdout, so a notification failure cannot change output or the exit code.
  [ADR 0005](decisions/0005-completion-notifications-through-terminal-sequences.md) records why
  terminal sequences were chosen over OS notification commands. It also owns `format_duration`,
  which `output` imports, so notifications, closing lines and progress lines format a duration
  the same way.

The dependency boundary is acyclic, and runtime code uses only the standard library.
[test_layering.py](../tests/test_layering.py) machine-enforces that contract: the layer order, each
module's stated import allowances, absolute internal imports, and the stdlib-only runtime.
The allow-lists cover every module and import edge; a new module or dependency needs an explicit
entry even if it points down the layer order. Keep [models.py](../src/pratfall/models.py) a
data-only kernel, with presentation wording and behavior in the CLI.
Invocation builders preserve argv execution and inherited native authentication and permissions,
except where a profile sets `provider` or `env`.
Native-agent stdin contains explicit bytes, including an empty input when appropriate; it never
inherits the terminal.

### Workflow orchestration

[workflow_plan.py](../src/pratfall/workflow_plan.py) holds the pure part: a workflow's parameters,
ready-work selection, item splitting and labeling, output joining, per-step and per-instance
arguments and the aggregate result, all over data passed in.
[fences.py](../src/pratfall/fences.py) (fenced-block extraction, shared with code extraction) sits
below it, while [nonblocking.py](../src/pratfall/nonblocking.py) (the nonblocking sink) sits below
[workflow_supervisor.py](../src/pratfall/workflow_supervisor.py) and
[cli/presentation.py](../src/pratfall/cli/presentation.py).
[workflow_supervisor.py](../src/pratfall/workflow_supervisor.py) owns child processes: spawning,
the selector loop, signal forwarding, teardown, stderr relay and result validation.
[workflow_run.py](../src/pratfall/cli/workflow_run.py) is the edge: flag rejection, preparation,
dry run, emission and notification. Dispatch hands a selector that names a workflow to
`run_workflow` after configuration loads, with a `WorkflowSetup` carrying a step preparer: a
closure over dispatch's own run preparation, passed in so that workflow_run never imports dispatch.

- **Parent and child.** The parent validates flags, binds parameters, resolves each step's
  timeout and the working directory, and reads the base input. It then hands every step's
  arguments and input, with `<output of STEP>` and `<item of STEP>` markers for what does not exist
  yet, to the step preparer, which runs the child's own path up to the built invocation and checks
  the executable. That resolves the profile, builds the adapter (running OpenCode's version probe),
  prepares schema and instructions and renders the prompt, but launches no agent. Problems from
  every step are reported together and nothing launches. It then
  supervises children from one selector loop: it starts every ready step (one at a time when
  `parallel` is false), reads their pipes without blocking, and records each result as steps
  finish. After the first failure it starts nothing new and lets running steps finish. A child is
  one `python -P -m pratfall __step` process in its own session.
- **Instances.** A step with `each` is split when its source succeeds, and each item becomes one
  instance, a child keyed `(step, item)`. The supervisor keeps counters rather than rescanning
  results: steps started, and per `each` step the instances launched, running and finished, plus a
  `failed` flag set where outcomes are recorded. `ready_work` takes those counts and starts the next
  items in order while fewer than `max_parallel` are running, so a pass costs the same at 4096
  items as at ten. The supervisor treats an `each` step as finished when every item has an
  outcome and passes its output downstream then; the workflow result recomputes the aggregate from
  the recorded outcomes. A failed instance stops new launches, and a split or limit error fails
  the step before any instance starts.
- **The `__step` protocol.** The hidden `__step` command is intercepted like `__complete`. With a
  terminal on stdin it fails at once with `'__step' is internal; workflows run it` (exit 2), since
  only a person typing it leaves stdin a terminal. The parent writes a JSON spec to an unlinked
  temporary file that becomes the child's stdin: `version`
  (1), `parent` (the workflow process's pid), `arguments` (a list of strings), `input` (a string
  or null), `config_digest` (the SHA-256 of the local config the parent loaded, or null) and
  `status_lines` (whether the child prints its launch and closing lines; the parent decides once
  from its own stderr being a terminal or `--progress`, because a child's stderr is a pipe). A
  child whose loaded local config has a different digest fails with `invalid_config` before
  validating native options. The spec is bounded by `workflow_spec_bytes` of the largest
  `max_prompt` among the workflow's steps, which the parent passes in `PRAT_STEP_SPEC_BYTES` and
  the child removes from its environment before reading. The parent raises its own soft
  `RLIMIT_NOFILE` for the run (on macOS up to `kern.maxfilesperproc`, read through `ctypes`;
  `workflow_supervisor` is imported lazily on workflow and `__step` paths rather than on every
  command, so `_ctypes` is only needed for workflow runs, as standard Python builds provide) and
  passes the soft limit it started with in `PRAT_STEP_OPEN_FILES`; the child removes it and
  restores that limit first, so the agent inherits it. The child moves the spec off fd 0, points
  fd 0 and `sys.stdin` at nothing, runs the ordinary run path with the step's input as its base
  prompt, and writes its usual `--json` result to stdout. A step child's result also carries
  `error.summary`, the closing-line text the parent prints for a failed step. It is private:
  `public_payload` in workflow_plan.py strips it from every step record and from the workflow
  result. Any new JSON emitter must go through `public_payload`. Arguments start with the selector,
  then `--json` and `--no-notify`, then the parent's `--config`, `--cwd`, `--timeout`, `--progress`
  and `--trace` when set, then one `--param NAME=VALUE` per parameter.
- **`-P`.** The launcher runs the interpreter with `-P` so the invocation directory, which is also
  the child's working directory, cannot shadow standard-library modules the child imports.
- **Results.** The parent accepts a child's stdout only as one JSON object with the documented
  run-result fields and a matching exit code. Anything else, an oversized result, or a failed
  spawn becomes a synthesized step result with only the common keys (`schema_version`, `status`,
  `exit_code`, `output`, `duration_ms`, `usage`, `cost_usd`, `error`), null usage and cost, and the
  matching error code. A hung child is torn down after its timeout plus two termination graces and
  a fixed slack, as `timeout`. The parent relays child stderr line by line with a `[STEP] ` prefix
  (`[STEP ITEM] ` for an `each` instance) through a nonblocking sink, splitting a line longer than
  64 KiB into prefixed pieces.
- **Signals and teardown.** The parent handles SIGINT, SIGTERM and SIGHUP, forwards each to every
  running child's process group once (SIGHUP as SIGTERM), starts no further step, and reports
  `interrupted` with `128 + signal`. A signal inherited as ignored stays ignored, so `nohup` keeps
  working. Teardown signals children directly: TERM, a grace period,
  TERM again, then KILL while any is alive. It does not use `runner.cleanup_process_group`, which
  probes a group after reaping. A child terminates itself with SIGTERM when its parent pid no
  longer matches the spec's `parent`.
- **Bounds.** Spec size, relayed line length and bound-output size are bounded; the prompt limit
  applies to each step's `input`, `as` item and bound values before launch (unbound user
  parameters are not counted there). `WORKFLOW_RESULT_BYTES` is one
  budget over the stdout of every child in the workflow, buffered or retained, so parent memory and
  the emitted result stay a constant multiple of it whatever the instance count: each text can
  appear in `items[]`, the `each` step's joined output and the top-level output. The child whose
  read crosses it fails with `stdout_limit_exceeded`, and the `each` and final-output joins are
  checked against the same constant.

[ADR 0006](decisions/0006-run-workflows-as-one-prat-process-per-step.md) records why steps are
separate processes, and how it relates to
[ADR 0004](decisions/0004-no-retries-fallback-or-implicit-install.md).

## Bounded output

[`JsonlConsumer`](../src/pratfall/consumer.py) owns strict UTF-8 and physical JSONL framing;
adapter consumers own event interpretation. The shared [`decode_with`](../src/pratfall/consumer.py)
convenience decoder feeds the same state machine used during execution. The registry identifies
which adapters use incremental consumption.

- Each physical event is limited to 8 MiB, excluding LF or CRLF. Whitespace and discarded events
  still obey this bound, but discarded output has no cumulative cap.
- `--trace` retains the first 8 MiB of native stdout and keeps feeding the adapter consumer past
  it; the replay then ends with one `prat:` truncation line.
- [`StateBudget`](../src/pratfall/consumer.py) allows 8 MiB of live retained state and 16,384
  logical records. Answer separators, identifiers, models, diagnostics, usage and cost snapshots
  count while retained. Replacement must refund the old payload. Numeric representations are
  bounded to 128 bytes.
- Adapters account for retained state through [`Retention`](../src/pratfall/consumer.py) named
  slots, with automatic replacement refunds. The slots track charges, not payload storage;
  adapters must still charge every retained value. `release` refunds a slot's bytes and record;
  `commit` stops tracking a slot, leaving its bytes charged permanently. `JsonlConsumer`
  owns the first-error-wins `malformed` policy and its retained diagnostic. An error found only
  when the stream ends, such as a missing terminal event, is returned from `result()` without
  charging the budget, so it reads `protocol_error` at any retained size. A consumer that
  retains an answer it never charged fails the cross-adapter bound
  [conformance](../tests/test_adapter_contracts.py).
- Whole-document JSON and text adapters use the runner's 8 MiB complete stdout capture; native
  stderr is capped at 2 MiB, and exceeding it fails with `stderr_limit_exceeded` and terminates
  the agent process. [`parse`](../src/pratfall/adapters/whole_json.py) re-checks
  that same `STDOUT_BYTES` document cap and supplies shared framing, Unicode, duplicate-key and
  numeric guards for every whole-document JSON adapter. The cap bounds input bytes, not the
  decoded object graph; a compact document expands severalfold in memory, and that transitive
  bound is the accepted ceiling.
- [limits.py](../src/pratfall/limits.py) owns every budget above: `STDOUT_BYTES`, `STDERR_BYTES`,
  `EVENT_BYTES`, `RETAINED_STATE_BYTES`, `RECORD_COUNT`, `NUMERIC_BYTES`. It also owns the
  `TERMINATE_GRACE` and `FINAL_DRAIN_GRACE` cleanup windows.

All nine whole-document JSON adapters share one strictness rule: Claude, Cursor, Droid, Gemini,
Goose, Grok, OpenClaw, Reasonix and Vibe reject a duplicate object key, a nonfinite number, a
numeric literal wider than `NUMERIC_BYTES`, nesting deep enough to exhaust the parser, and an
unpaired surrogate anywhere in the document, including in fields that adapter never reads. The
duplicate-key, numeric and nesting guards run inside `parse`, while the nonfinite and
unpaired-surrogate walk applies to a successfully-shaped document, so a provider or protocol
failure detected earlier takes precedence. Claude, Cursor, Gemini and OpenClaw accepted all of
those before 2026-09-14; one shared rule was chosen over four divergent ones, and the tightening is
deliberate rather than a compatibility guarantee. Rejections name the underlying reason: `parse`
reports the standard-library decoder message, lowercased with its line and column, a duplicate
object key, an over-wide numeric literal or excessive nesting behind each agent's own message
prefix. `JsonlConsumer` reports a decoder message the same way with the column only, after the
record's `on line N`.

Preserve `ConsumerFailure.decoded` when changing consumer error handling: it carries the usable
partial answer and accounting. Whole-document adapters clear an unencodable answer so the result
can still be emitted; a surrogate in an ignored field can leave a valid answer intact.

Schema input is limited to `SCHEMA_BYTES` (1 MiB); input and retained answers are checked at
`JSON_DEPTH` (64 containers) before serialization or dataclass copying. Strict input parsing
rejects duplicates, nonfinite/over-wide numbers and invalid Unicode. `retain_answer` charges the
encoded structured representation and independently retained output string in one replaceable
retention slot; replacing a value refunds both. Claude also charges usage, models, cost and errors.
`JsonValue` represents recursive JSON in decoded and normalized results. All run/error envelopes
carry nullable `structured_output`, while `output` stays a string and schema version is 1.

## Completion and accounting

Structured adapters require their own native completion contract and recognize verified semantic
provider failures even after process exit zero. Normalization removes only terminal CR/LF from
every agent's output; text decoders keep native banners and progress in the returned answer.

Do not share terminal rules by schema resemblance: [Qwen](reference/qwen.md) and
[Amp](reference/amp.md) differ on repeated results. Native success alone can be insufficient, while
empty text can be valid; the [agent references](reference/overview.md) establish each contract.

[`normalize`](../src/pratfall/output.py) applies precedence in this order: interruption, runner
timeout, runner error, decoded native timeout, native signal or nonzero exit, decoder error,
success. Consequently, native nonzero exit takes precedence over ordinary protocol errors.
Its `native_exit` message includes captured stderr followed by a recognized provider error,
with identical diagnostics included once,
bounded to 4,096 diagnostic characters plus a truncation marker. The native status remains the
exit code unless it is one of Pratfall's reserved codes (2, 124, 126, 127, 128 and above), which
exit 1; malformed protocol details do not replace the native failure.

Populate nullable usage, `reported_models`, and `cost_usd` only from verified native mappings.
[`model_map`, `model` and `cost`](../src/pratfall/adapters/accounting.py) validate nonempty UTF-8
model identifiers and finite nonnegative USD costs. Keep valid accounting alongside provider,
protocol, runner and timeout failures; never substitute a reported model for the requested `model`.

Replacing accounting snapshots must refund retained state, and cumulative snapshots must not be
summed. See [OpenCode](reference/opencode.md) for per-step replacement and unknown totals, and
[Reasonix](reference/reasonix.md) for native field names that misrepresent token or currency units.

## Deadline, cleanup and diagnostics

The runner starts a new process group, drains stdout and stderr concurrently, and enforces one
monotonic run deadline. [`_terminate_and_drain`](../src/pratfall/runner.py) sends SIGTERM, then
SIGKILL after a bounded grace period, and verifies both parent reaping and group disappearance.
Repeated interruptions accelerate termination. Timeout/interruption cleanup feeds trailing bytes
before finalizing the consumer once; after a hard local output failure, stdout drains without
reparsing. [interruption.py](../src/pratfall/interruption.py) is the one signal seam: `handler_for`
builds a first/repeat handler over shared `InterruptionState`, and `install`, `restore` and the
`handling` context manager swap SIGINT and SIGTERM dispositions, or an optional `signals` tuple
passed to `install` and `handling`, and restore the previous ones after successful installation.
`install` leaves a signal that is already ignored alone, so a signal inherited as ignored stays
ignored. The runner, the workflow parent, prompt input and the editor pass SIGHUP as well; the
runner stops the agent's process group with SIGTERM for any of the three, so closing the terminal
does not orphan the agent, prompt input aborts reading, the editor removes its temporary draft, and
file-transport schema snapshots unwind during execution cleanup.
The runner, prompt input, editor and version probes share this seam.

Cleanup covers the owned POSIX process group. Deliberately detached descendants and externally
managed server processes are outside that boundary. Ordinary successful completion preserves
native background-process behavior.

Schema decoder failures also clean the group after parent exit, including consumed captures. They
remain decoded errors so native exit precedence stays intact; cleanup failures are reported on
stderr even when a higher-priority native status wins.

Encoding and presentation errors discovered after parent exit still invoke group cleanup through
[`_after_run_failure`](../src/pratfall/cli/dispatch.py): descendants can survive after closing the
pipes. An unexpected exception is handled twice for the same reason: once where the process result
is still bound, so cleanup runs, and once around the whole run as the last resort; both paths
report `internal_error` rather than a traceback. The runner cleans its owned process group before
re-raising unexpected execution or consumer exceptions, even after the native parent exits.
Both ordinary and progress diagnostics preserve the
decoded answer and accounting when stderr fails. Ordinary
diagnostics flush before final result emission; a failed stream is redirected to prevent another
flush at interpreter shutdown from replacing the normalized exit code. The progress sink is
deliberately never redirected: it writes with `os.write`, so no buffer survives to be flushed.
A zero-signal `killpg` probe returning EPERM keeps the group pending within the existing deadline;
persistent denial fails cleanup, and SIGTERM/SIGKILL permission errors remain explicit failures.
This handles macOS group teardown where a successful SIGTERM can precede a denied existence probe;
the [XNU implementation](https://github.com/apple-oss-distributions/xnu/blob/f6217f891ac0bb64f3d375211650a4c1ff8ca1ea/bsd/kern/kern_sig.c#L1709)
excludes zombie group members.
[`test_cleanup_rechecks_group_after_transient_probe_permission_error`](../tests/test_runner.py)
preserves this case.

stdout contains final text or one JSON result. Native stderr and Pratfall diagnostics use stderr.
One execution path emits the launch line, native stderr and the completion line through the
invocation's diagnostics writer, so progress is a choice of writer rather than a second run path.
Trace mode replays captured native stdout on stderr before the completion line.
Native stderr and trace replay pass through unchanged, but every `prat:` line, including native
error messages, workflow failure lines and progress, escapes C0, DEL and C1 control characters
other than tab (`\x1b`, `\r`, `\n`) and the bidirectional controls U+202A–U+202E and
U+2066–U+2069 (`\u202e`), so agent-supplied text cannot inject terminal sequences or forge a
Pratfall line. Dry-run text escapes the same characters except newline in the command, prompt and
the other preview lines; `--json` previews keep them as JSON data.
The presentation layer's `_StdoutLatch` records whether a result may have been written and never
resets that state. It observes the actual `print` operation because stdout may use an encoding
other than UTF-8. `UnicodeEncodeError` means no bytes were committed; other write failures may be
partial, so their fallback uses stderr to avoid appending a second result.
Opt-in progress uses the static [`Activity`](../src/pratfall/models.py) category vocabulary, whose
labels live in `ACTIVITY_LABELS`, through the
[`_ProgressDiagnostics`](../src/pratfall/cli/presentation.py) sink. It and the workflow stderr
relay write through [`write_nonblocking`](../src/pratfall/nonblocking.py), which never changes
stderr's descriptor flags: `O_NONBLOCK` belongs to the open file description, which stdout shares
under `2>&1` or on a terminal, so setting it would make result writes fail with `BlockingIOError`.
Instead each write of at most `PIPE_BUF` bytes waits for `select` to report the descriptor
writable, and a full descriptor drops the write. Backpressure therefore drops progress writes
while the agent runs rather than delaying the run; the workflow relay instead holds what the
descriptor cannot take, up to `STDERR_BYTES`, and drops lines beyond that. Once a run's agent has
exited, its trace replay, native stderr and closing line wait for the descriptor instead, within
one second overall, as does the relay's held output once the last step has exited; if that runs
out, or the relay dropped lines, the rest is dropped and the run ends with one
`prat: stderr output truncated` note on a new line. Other sink failures enter normal cleanup
and result handling.

[`run_log.py`](../src/pratfall/run_log.py) builds and appends the opt-in `PRATFALL_RUN_LOG` record.
The single-run path, which `prat __step` shares, calls it after the result is flushed to stdout, so
a slow or locked log cannot hold back an answer, and also when that write fails. The exclusive lock
is polled for at most `LOCK_WAIT`, because a blocking `flock` would let one stuck holder hang every
run. The record names its fields one by one rather than filtering the result, so a new result field
cannot leak into the log.

[`_doctor`](../src/pratfall/cli/doctor.py) reuses the runner with a three-second deadline and
64 KiB per-stream bounds. The CLI selects opaque text and records per-agent probe errors;
the catalog owns probe arguments. An adapter that sets `for_version` gets the same probe
(`probe_version`) before every run and dry run, with a 15-second deadline that does not count
against `--timeout`, and returns the adapter whose `validate`, `build` and consumer serve that
version; OpenCode uses it to choose between its 1.x and 2.x argv and stream rules. Dispatch probes
after the cheap configuration checks and before reading the prompt, then validates the selected
adapter through the same option-origin labelling, so version-dependent rejections never consume
input. The selected adapter then serves the build, the consumer and the decode fallback for that
run. Probe failures raise before launch with the probe's error code, and an interrupted probe exits
like an interrupted prompt read. Within a workflow parent's pre-flight check, probes are memoized
by `(command, env, cwd)` so steps sharing an OpenCode command probe once; each launched workflow
step is its own `prat __step` process and probes again, which costs one short native start per
OpenCode step.

## Extending an adapter

Keep the builder, decoder and protocol state in the adapter; register its callables explicitly on
an [`Adapter`](../src/pratfall/adapters/registry.py) record with exactly one of `whole_document` or
`consumer`; supplying both or neither raises at import.
`validate` takes the resolved profile, so cross-field native rules stay in the adapter that owns
them; `build` assumes the CLI already validated at the trust boundary and never revalidates.
A version-specific record returned by `for_version` must also be listed in `ADAPTER_VARIANTS`, so
`config validate`, `doctor`, and the cross-adapter contract and retention suites exercise it
alongside the base records.
Use [`validate_flags`](../src/pratfall/adapters/native_args.py) with a known-flag table of
documented flags and their arity, and a reserved list. Any other dash token passes as a single
token, so the reserved list is the safety boundary. It holds a native flag only if the flag breaks
Pratfall's run: (a) output format, streaming or verbosity that changes what Pratfall parses; (b)
prompt transport and input files; (c) interactive or TUI, background, remote and server modes; (d)
session, resume and fork flags, and flags that move the session store; (e) help and version; (f)
flags a public option sets, including the working directory behind `--cwd`. Flags that persist
native settings, select a config file or profile (unless it also moves the session store (d)),
change permissions or retry are the user's choice, as when they type the agent's command, and pass.
Native CLIs change faster than a known-flag table can follow, so unknown flags pass rather than
wait for a release. Pratfall still controls arity without knowing the flag: it never treats the
next word as an unknown flag's value, and a bare word that is not a known flag's value is rejected,
since the agent could read it as prompt text. Where a native parser could take a token Pratfall owns
as a flag's value, that token goes before the native arguments, so a forgotten value reaches the end
of argv and the agent's own parser reports it: Kimi's `--prompt=TEXT` (commander takes any next
token), Codex's stdin marker `-` (clap takes a lone `-`), and Cursor's `agent` subcommand. Cortex
is the exception, placing `exec` after native arguments.
Cursor's prompt must still follow `--`, which commander would take as a forgotten value. The other
adapters' trailing prompt tokens start with a dash or follow `--`, which their parsers do not take
as a value. An unknown long flag that is a prefix of a reserved one, or a
short token that starts with a reserved short flag, is rejected as reserved, because many parsers
expand abbreviations or join values to short flags. A single-dash token is read as a group of
short flags up to the first known flag that takes a value, so `-vC` is rejected when `-C` is
reserved; adapters whose parser never attaches `-xVALUE` (yargs, Effect) check every letter. A
camelCase or `--no-` spelling of a reserved long flag is rejected too, and Go-flag adapters treat
`-name` as `--name`. `--help`, `-h` and `--version` are reserved everywhere. Response files and
`--` are rejected. Trusted executable wrappers cover reserved options.

A native control becomes a public Pratfall flag or config key only when at least two agents support
it and its value means the same thing on each, or when it is a single setting that profiles pin and
runs routinely override, as `--model` is. Everything else is a native argument;
[ADR 0007](decisions/0007-add-a-public-flag-only-for-a-shared-value.md) records the rule and the
flags it removed.

Check the relevant [native evidence](reference/overview.md) before exposing capabilities or
accounting; the [fast-mode mappings](reference/overview.md#shared-controls-and-accounting) show why
native config flags may need reserving. Exercise native completion, replacement budgets, malformed
output and cleanup through fake commands in the matching tests; those tests must not spend
inference credits.

## Test isolation and evidence

Run repository checks from the repository root; pytest's configured cache and temporary paths are
relative to that directory. `just check`, `just coverage` and `just build` are separate gates.

Parser and consumer probes need explicit fake executable prefixes, isolated config/XDG paths,
and a restricted PATH. The source-test fixture defaults to the system-only PATH; rejection tests
can also use `no_process_spawn` to fail at the external process boundary. Calling the real parser
can reach execution or `config init`; a parser-only
test intent does not isolate those effects. Specify expected argv and output independently of
production builders. Give the harness its own deadline and cleanup.

Patch the module that reads a binding and assert that the fake was reached. Patching a package
re-export can leave the real execution path active while a test passes. Module-object patches
avoid obsolete import paths, but mypy does not check their string attribute names.

[Retention tests](../tests/test_retention_contract.py) pin exact byte and record boundaries,
chunk variation, replacements and transient peaks. Update order matters: Codex charges completion
usage before releasing the answer identifier, so the peak charge determines acceptance even when
the final totals match. Bound-conformance tests must check answer-length-dependent charging;
typing and linting cannot detect retained payloads that bypass the budget.

When mutation-testing these contracts, confirm the source edit landed and clear the relevant
bytecode caches between runs. Same-size edits and reversions within one timestamp second can
otherwise reuse stale `.pyc` files and make the test result misleading. Retention and whole-document
conformance matrices check their membership against the adapter registry, so adding an adapter
requires a matching conformance case or an explicit text-only classification.

[Installed-package checks](release.md#check-installed-packages-locally) exercise the wheel's shared
Q/E scenarios and both wheel and sdist adapter, W01–W07 prompt/control scenarios and F01–F02
workflow scenarios. The prompt/control checks include exact composition and preview bytes,
extracted success/failure answers with retained
accounting and raw traces, and piped input/output alongside a controlling-terminal fake editor.
Terminal restoration and temporary-file removal are observed before emergency cleanup, for both an
accepted edit and an empty rejected edit. W04–W07 cover combined public controls, four-layer
configuration, native schema protocols and early rejection with stdin held open. Schema snapshot
bytes, permissions and lifetime are observed inside the native fake; removal is checked after
the entrypoint returns. Independent expected argv covers eight of the ten agents with public
control support; Kilo and Pi attachments are covered by source tests only.
E13/E14 remain `Not run` in the installed
report because adversarial framing and stderr transport are covered by source tests. Per-agent
tests supply the full malformed-output and retained-state matrices;
[harness regressions](../scripts/test_qa_installed.py) exercise its assertions separately.
Fixture success establishes wrapper behavior against the documented protocol, not authenticated
vendor compatibility.

Lifecycle fixtures hold a descendant advisory lock and synchronize readiness before flooding or
signaling. Lock release must be observed after Pratfall completes and before emergency cleanup.
Input-signal checks wait for handler readiness through a harness-only bootstrap; progress checks
observe stderr while the native fake still waits for release. Fixed startup sleeps and observations
made after emergency cleanup cannot establish these properties.
Editor timing tests wait for editor readiness, hold the editor open beyond the agent timeout, and
leave enough agent startup time for a busy host. `just coverage` also measures Python
subprocesses (`patch = ["subprocess"]` in pyproject.toml), so editor PTY children and CLI runs
count toward module coverage.

OpenCode and Kilo import their common JSONL protocol from `adapters/opencode_stream.py`, while
keeping native argument validation and invocation construction separate. Kilo sets only its child
invocation's `KILO_NO_DAEMON=1` through immutable `Invocation.env` overrides merged into the
child environment by the runner, preventing implicit daemon attachment. The configured executable
remains the directly spawned command, preserving startup-error classification.

An adapter that needs a credential sets `Adapter.provider_key` on its registry record, writes
`${NAME}` placeholders into `Invocation.env`, and lists those names in `private_env`. It never
writes the value. Dispatch expands them after build, after `_check_provider_key`, and appends the
profile's `env`. A name the adapter already sets is a conflict error. Previews hide `private_env`
values and show only their names. Adapters whose provider-routed cost is an estimate set
`Adapter.estimated_cost = True` on their registry record so normalization clears `cost_usd` when
routing through a provider. Shared provider helpers live in
[adapters/providers.py](../src/pratfall/adapters/providers.py).
