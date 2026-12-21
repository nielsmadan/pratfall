# Upgrading

Read the notes for each release after the one you are upgrading from.

- [Upgrading to 1.5.0](#upgrading-to-150)
- [Upgrading to 1.4.0](#upgrading-to-140)
- [Upgrading to 1.3.0](#upgrading-to-130)
- [Upgrading to 1.2.0](#upgrading-to-120)
- [Upgrading to 1.1.0](#upgrading-to-110)
- [Upgrading to 0.9.1](#upgrading-to-091)
- [Upgrading to 0.9.0](#upgrading-to-090)

Built-in agent names, aliases and management commands win over profile and workflow names. When an
upgrade adds a built-in named like one of your profiles or workflows, Pratfall drops only that
entry, with one warning per invocation, and everything else keeps working. Using the name fails with
the same text rather than running the built-in agent with your prompt: `prat NAME`,
`prat help NAME`, a workflow step whose `profile` is NAME, and a profile that `extends` it. A
management command of that name runs as usual. `prat config validate` reports every collision and
exits 2. Rename the entry and update commands that use it.

## Upgrading to 1.5.0

An agent that dies from a signal while Pratfall was not interrupted, such as one the kernel kills
for running out of memory, now reports `status: "error"` instead of `"interrupted"`; the error code
stays `native_signal` and the exit code stays `128 + signal`. `interrupted` now always means
Pratfall itself was stopped, and such a run now sends the completion notification as a failure.
Every run result, and the result of every workflow step that ran, gains `native_signal`, the
signal's name (`"SIGKILL"`) or null, and `native_exit_code` is null instead of a negative number
when a signal ended the agent, including one Pratfall stopped on a timeout or interruption. The
message reads `Claude Code died from SIGKILL (signal 9)`. Scripts that read a negative
`native_exit_code` or `interrupted` as an agent crash should read `native_signal`, or `error.code`
`native_signal`.

`prat doctor` now checks the config as `prat config validate` does and reports the problems it
finds instead of refusing to run. It prints a `Config` section, an `Agents` section and a last line
`no problems found`, `1 problem found` or `N problems found`, and exits 2 for a config problem and
127 when no agent is installed, where it used to exit 0. A script that runs `prat doctor && …`
now stops on a broken setup. Its JSON renames each agent's `available` to `installed`, adds
`files`, `problems` and `notes` in the `config validate --json` shape, and adds `status`,
`exit_code` and `error` when there is a problem. Read `.agents[].installed` instead of
`.agents[].available`.

A `.pratfile` owned by another user is no longer loaded, even in a trusted directory, and `prat
trust` now refuses a directory that another user owns or that other users can write to. On a
shared machine, a run that relied on such a file now fails with the owner's name; review the file
and pass it with `--config PATH`, or copy it to a folder you own. A directory trusted before this
release stays in the trust store.

A `.pratfile` that links to the global config file now loads as the global config, so relative
paths in it resolve from the global file's directory instead of the repository. Pass the link with
`--config PATH` to keep resolving them from the repository.

A prompt over its limit now names where the limit was set: `prompt is N bytes; the limit is 4 MiB
(built-in default); raise max_prompt to send more`, or `the limit is 1 MiB (Gemini takes the
prompt as an argument)` for an agent that takes the prompt as an argument. A workflow step whose
input and bound parameters are too large reports `input and bound parameters are N bytes; the
limit is 4 MiB (largest step max_prompt in workflow 'NAME'); raise max_prompt to send more`.
Invalid Codex or Qwen JSONL, an invalid JSON document from Claude Code, Cursor, Droid, Gemini,
Goose, Grok Build, OpenClaw, Reasonix or Mistral Vibe, and a bad `--schema` file name the reason,
such as `duplicate key 'x'` or `NaN is not allowed`. Scripts that match the old
`the limit is 4194304 (4 MiB)`, `the limit for Gemini is`, `exceed the 4194304 byte limit`,
`duplicate object key` or `nonfinite number` text should match the new messages, or read
`error.code`, which is unchanged. A number too large for a float, such as `1e400`, still reads
`JSON contains a nonfinite number`.

A Cursor run that sets a model through `--model`, a profile or `[defaults]` now prints `prat:
warning: Cursor saves the model from --model as its default for later sessions` on stderr, also
with `--dry-run` and `--json`; stdout and exit codes are unchanged. A workflow prints it under the
prefix of each such step, in a run and with `--dry-run`. A script that expects an empty stderr from
such a run should allow this line. See [Cursor](agents.md#cursor).

On Linux, an agent that takes the prompt as an argument now accepts at most 131,071 bytes less the
flag that shares the prompt's argument, such as Gemini's `--prompt=` (131,062 bytes), instead of
1 MiB; Linux limits one argument to 128 KiB, its terminating NUL included. A larger prompt fails
before launch with `the limit is 131062 bytes (Gemini takes the prompt as an argument; Linux limits
one argument to 128 KiB)`, exit 2, where it used to fail at launch with exit 1. `prat list agents
--json` and `prat help AGENT` report that `argument_prompt_limit`. A command line the system
refuses as too long now reads `the command line for 'gemini' is too long for the system (E2BIG)`
instead of `cannot start executable 'gemini': [Errno 7] Argument list too long: 'gemini'`; the exit
code stays 1.

`output` now drops trailing line breaks for every agent, so `PRAT_OK\n` reads `PRAT_OK`. Every
agent except Kiro, Hermes, Cortex Code, Crush and Devin, which already dropped it, used to keep a
line break its answer ended with.

A run or workflow whose profile chain fails because a local `.pratfile` replaced a profile in
it now prints `prat: warning: … profile 'review' replaces the profile from …` on stderr before the
error, as a successful run does; the error and exit code are unchanged. A script that expects only
the error line on stderr should allow this warning. See
[Merge global and local settings](profiles.md#merge-global-and-local-settings).

An unknown selector now gets a near match among management commands too, and for one swapped pair
of letters, so `prat doctr` reads `unknown selector 'doctr'; did you mean 'doctor'?` and `prat
completion zhs` suggests `zsh`. Without a near match the hint reads `run 'prat list' to list
selectors or 'prat --help' to list commands` instead of `run 'prat list' to list choices`. A
negative number after `--timeout`, `--max-turns` or `--max-budget-usd` now fails with the range
error, such as `--timeout '-1': expected a positive number, 0 or none`, instead of `--timeout
requires a value; '-1' is not a value; write --timeout=-1 if it is`. A second `--` now reads
`arguments after --: a second -- is not accepted` instead of naming `'--'` as a positional native
argument, and a `--` in a profile's `native_args` reads `PATH: profiles.NAME.native_args: '--' is
not accepted`. A workflow step with no prompt and no input reads `workflow 'NAME' cannot start: step
'STEP' has no prompt and received no input`, without a colon after the step, in the stderr line and
in the JSON `error.message`; `problems[].message` is unchanged. The exit code stays 2.

Agent output that is not valid JSON now gives the decoder's reason in lowercase with its position:
`invalid Claude Code JSON: expecting property name enclosed in double quotes (line 1, column 2)`,
or for JSONL `invalid Codex JSONL on line 1: expecting value (column 1)`, where it used to read
`invalid Claude Code JSON: Expecting property name enclosed in double quotes`. A reason that ends
in `at` drops it, with `starting`, before the position: `unterminated string (line 1, column 5)`
instead of `Unterminated string starting at`. `error.code` is unchanged.

When Claude Code marks its result as an error (`is_error: true`), or an OpenClaw error payload
(`isError: true`) has the same text as `final`, that text is now only the error message, in the
closing line and in `error.message`: stdout is empty and `output` is `""`, where the text used to be
printed as the answer as well. A partial answer from a failed run, such as a timeout or an
interrupted run, still goes to stdout.

An operating-system error now reads in plain words, without Python's errno text or a second copy of
the path: an unreadable config reads `PATH: cannot read config: permission denied` instead of `PATH:
cannot read config: [Errno 13] Permission denied: 'PATH'`. Attachments, `--add-dir`, `--schema`, the
trust store, `prat config init`, the editor and agent start-up read the same way. Messages that
already gave the bare reason now lowercase it, such as `-f: cannot open prompt file PATH: permission
denied` and `cannot start executable 'x': no such file or directory`. `-e` or `--edit` without a
controlling terminal reads `-e: editing needs a terminal; no controlling terminal is available`,
naming the flag as typed, instead of `cannot edit prompt: [Errno 6] Device not configured:
'/dev/tty'`. `--cwd`, `--add-dir` and `prat trust` report a path that does not exist as `--cwd: does
not exist: PATH` (`PATH: does not exist` for `prat trust`) instead of `not a directory`, which now
means a path that exists but is not a directory. `cannot edit prompt:`, `cannot prepare schema
snapshot:` and `cannot write agent input to a temporary file:` name the path before the reason, as
in `cannot edit prompt: /dev/tty: permission denied`. Exit codes and `error.code` are unchanged.

A config or `.pratfile` that is not UTF-8 now reads `PATH: config is not valid UTF-8 (byte 0xff at
offset N)` instead of `PATH: cannot read config: 'utf-8' codec can't decode byte 0xff in position
N: invalid start byte`. An editor command with an unmatched quote in `VISUAL` or `EDITOR` reads
`cannot edit prompt: no closing quotation` instead of `cannot edit prompt: No closing quotation`.

## Upgrading to 1.4.0

`prat config path` now lists every config file in effect as `global  PATH` and `local   PATH`
lines with a note for a file that is not loaded, instead of printing the global path alone. Its
JSON replaces the `path` key with `files`, an array of records; read `.files[0].path` for the
global path.

`attachment_types` values are now tokens shared across agents: Copilot reports `document` instead
of `native document`, and Pi reports `text` instead of `text file`, in `prat list agents --json`,
`prat help AGENT --json` and the `prat help` supported line. Compare against `image`, `document`,
`text` and `file`.

`prat config validate --json` now prints one shape whether it passes or fails: `valid`, `files`,
`problems` and `notes`, with `status`, `exit_code` and `error` added on failure. `files` holds the
`config path --json` records and replaces the removed `path`, `sources` and `exists` keys: read
`[.files[] | select(.loaded) | .path]` for the loaded files. A malformed value or an untrusted
`.pratfile` is now one record in `problems` instead of a bare error object.

The default prompt limit for agents that read the prompt from stdin falls from 8 MiB to 4 MiB, and
template definitions lose their separate 1 MiB limit. A larger prompt now fails with `prompt is N
bytes; the limit is 4194304 (4 MiB); raise max_prompt to send more`. Set `max_prompt = "8m"` in
`[defaults]` or a profile to keep the old limit. `prat help AGENT` shows `max_prompt` in a settings
table instead of `prompt_limit` in its first line, which now names `argument_prompt_limit=1 MiB`
for agents that take the prompt as an argument.

`--dry-run` now checks that the agent's executable is found, on the `PATH` the run would use, and
fails as the run would: `executable 'gemini' was not found`, exit 127 (126 for a file that cannot be
executed). A script that dry-runs an agent that is not installed to see its command now needs a
stand-in executable on `PATH`, or a `command` set in `[agents.NAME]`. A workflow checks every step
the same way, for real runs and `--dry-run`, and fails before its first launch with one `workflow
'NAME' cannot start: step 'STEP': MESSAGE` line per failing step. Problems that stopped a workflow
before any step launched, such as a step whose profile `env` names an unset variable, now return the
workflow JSON result with every step `skipped` and a `problems` list, not the plain run shape, and
are reported for every failing step instead of the first.

A workflow's `--dry-run` text now follows each step line with that step's own dry-run block
(`command:`, `cwd:`, `prompt:` and the rest), indented, with a blank line between steps; a script
that reads the step lines should take only the lines that are not indented. Its JSON steps gain
`invocation`, the step's single-run dry-run object.

## Upgrading to 1.3.0

One `prat list` command replaces the four listing commands: `prat agents`, `prat profiles`,
`prat templates` and `prat workflows` are now `prat list agents`, `prat list profiles`, `prat list
templates` and `prat list workflows`. With `--json` each prints the same key and records as before,
with new fields added: `extends` and `source` on profiles, `installed` on agents. The text listing
is now an aligned table. `agents`, `profiles`, `templates` and `workflows` are no longer reserved,
so they are legal profile and workflow names again; `list` is now reserved, so rename a
`[profiles.list]` or `[workflows.list]` and update invocations that select it.

A separate value that starts with a dash is now refused rather than taken as the value: `--model
-name` and `--add-dir -dir` fail with `--model requires a value; '-name' is not a value; write
--model=-name if it is`. Write `--model=-name` and `--add-dir=-dir`. A lone `-` is still a value.

Piped stdin beside an explicit prompt is no longer read: `git diff | prat cc "review"` no longer
reads the diff; write `git diff | prat cc --context - "review"`. The diff now arrives under a
`# Context: stdin` header. `--context -` now means stdin, so write `--context ./-` for a file named
`-`. A workflow given text, `--prompt` or `--file` no longer reads stdin either. A template run
with no explicit prompt still takes stdin as `$input`, so `git diff | prat cc -t review` is
unchanged.

`--max-ai-credits` and the `max_ai_credits` setting are removed; only Copilot supported them. A
config file that still sets `max_ai_credits` fails as an unknown field naming the file and key.
Pass Copilot's own flag instead: `native_args = ["--max-ai-credits=50"]` in a Copilot profile, or
`prat copilot "…" -- --max-ai-credits=50`.

Copilot no longer takes `--session-id` or `session_id`: an id matching an earlier Copilot session
resumed that conversation instead of starting a new one. A Copilot run, profile or `[defaults]`
that sets it now fails with `--session-id: Copilot does not support a session id` (or the config
file and key). Copilot still reports `native_session_id`. Claude Code and Grok keep the setting.

The default `timeout` rises from 600 to 3600 seconds, so ordinary long agent tasks are no longer
cut off at ten minutes. Set `timeout = 600` in `[defaults]` to keep the old deadline. `timeout =
"none"` (or `0`, or `--timeout none`) now turns the deadline off; a workflow applies it to every
step and drops the step backstop too.

Arguments after `--` are now appended to the profile's `native_args` instead of replacing them,
so `prat reviewer "…" -- --strict-mcp-config` keeps a Claude profile's `--disallowedTools=Bash`.
A native flag that a profile sets can no longer be dropped from the command line; select another
profile instead.

`--tools`, `--disabled-tools` and the `tools` and `disabled_tools` settings are removed: tool names
differ on every agent, so each list only renamed one agent's own flag. A config that still sets
`tools` or `disabled_tools` fails as an unknown field naming the file and key, and the run flags
fail as unrecognized arguments. Move each list into the agent's own flag in `native_args`: Claude
`native_args = ["--tools=Read,Grep", "--disallowedTools=Bash"]`, Pi `["--tools", "read,grep"]`,
Droid `["--only-tools=Read,Grep"]`, Qwen `["--core-tools=ReadFileTool"]`, Vibe
`["--enabled-tools=read*"]`. `prat list agents --json` no longer reports the `tools`,
`disabled_tools`, `tools_empty`, `tools_scope` and `disabled_tools_scope` capabilities. See
[native tool flags](running.md#limit-tools-with-native-arguments).

`--native-agent` and the `native_agent` setting are removed: agent names belong to each native CLI.
A config that still sets `native_agent` fails as an unknown field naming the file and key, and
`--native-agent` fails as an unrecognized argument. Use `native_args = ["--agent=NAME"]` in the
profile, or `prat cc "…" -- --agent=NAME`. Vibe's native `--agent` is no longer refused, and
`prat list agents --json` no longer reports the `native_agent` capability.

A collision reports `FILE: profiles.NAME is shadowed by the built-in agent 'NAME'; rename it`,
naming `the alias 'NAME' of the built-in agent 'AGENT'` or `the command 'NAME'` instead where that
applies, and `workflows.NAME` for a workflow. Templates have their own names and never collide.

## Upgrading to 1.2.0

`prat trust` is now a management command, so `trust` is a reserved name: rename a
`[profiles.trust]` or `[workflows.trust]`, for example to `[profiles.my-trust]`.

`.pratfile` discovery now searches parent directories. In a subdirectory below an untrusted
`.pratfile`, Pratfall used to run with the global config only; it now refuses until you review that
file and run `prat trust` on its directory. A `.pratfile` in a parent directory also now applies to
every subdirectory that has none of its own.

In `--dry-run --json` previews, `schema_transport` is now the token `inline` or `file`, replacing
`inline JSON` and `temporary prepared file`. Update scripts that compare it; the text preview keeps
the readable wording.

A native exit status of 2, 124, 126, 127 or 128 and above now makes Pratfall exit 1, so those codes
keep only their [Pratfall meaning](json.md#errors-and-partial-results). Other native statuses still
pass through. Scripts that branched on such a native status should read `native_exit_code` from
`--json` output instead.

Two run flags were renamed to match their config keys, with no old spellings kept: `--attach` is
now `--attachment` (key `attachments`) and `--disable-tools` is now `--disabled-tools` (key
`disabled_tools`). Update scripts and aliases that pass the old flags, which now fail as
unrecognized arguments. Native arguments after `--` are not affected.

The new built-ins reserve `goose` and `kilo`. Rename colliding profiles, for example
`[profiles.goose]` to `[profiles.my-goose]`, keeping its agent and settings.

OpenHands and iFlow have been removed: delete or retarget any `[agents.openhands]`,
`[agents.iflow]`, or profiles selecting `openhands`/`oh`/`iflow`/`if`. The `kimi` selector now
requires Kimi Code 2.1.1+, not the retired Python package; remove legacy native flags such as
`--thinking`, `--plan`, and `--final-message-only`. Run `prat config validate` before use.

`workflows` is also reserved, for the command that lists [workflows](workflows.md). Rename an
existing `[profiles.workflows]` and update invocations that select it. A profile and a workflow
cannot share a name.

## Upgrading to 1.1.0

`completion` is also reserved, for the shell completion command. Rename an existing
`[profiles.completion]` and update invocations that select it before upgrading.

## Upgrading to 0.9.1

`templates` is also reserved. Rename an existing `[profiles.templates]` and update invocations
that select it before upgrading.

## Upgrading to 0.9.0

Agents with names of four letters or fewer now use their full names. Update commands and profile
`agent` fields that use these former aliases:

| Former alias | Use instead |
| --- | --- |
| `ki` | `kiro` |
| `wp` | `warp` |
| `qw` | `qwen` |
| `km` | `kimi` |
| `mv` | `vibe` |

The former aliases are available as custom profile names.
