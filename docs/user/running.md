# Running prompts

Run one prompt using an [agent name or alias](agents.md), or a [profile you've configured](profiles.md):

```sh
prat cx "review this change"
```

- [Supply a prompt](#supply-a-prompt)
- [Apply a template](#apply-a-template)
  - [Fill prompt parameters](#fill-prompt-parameters)
- [Include context files](#include-context-files)
- [Edit the prompt](#edit-the-prompt)
- [Extract code](#extract-code)
- [Set options and limits](#set-options-and-limits)
- [Pass native arguments](#pass-native-arguments)
- [Preview a run](#preview-a-run)
- [Watch progress and diagnostics](#watch-progress-and-diagnostics)
  - [Colour](#colour)
- [Get a completion notification](#get-a-completion-notification)
- [Handle timeouts and failures](#handle-timeouts-and-failures)
  - [Recover from a failed run](#recover-from-a-failed-run)
- [Exit codes](#exit-codes)
- [Use Pratfall in scripts and CI](#use-pratfall-in-scripts-and-ci)
- [Log every run](#log-every-run)
- [Output limits](#output-limits)
- [Include extra directories](#include-extra-directories)
- [Append instructions](#append-instructions)
- [Limit tools with native arguments](#limit-tools-with-native-arguments)
- [Select a native agent](#select-a-native-agent)
- [Name the session](#name-the-session)
- [Native attachments](#native-attachments)
- [Request schema output](#request-schema-output)

## Supply a prompt

Choose one explicit prompt source:

| Source | Example |
| --- | --- |
| Inline text | `prat cx "review this change"` |
| File | `prat cx --file request.md` |
| Explicit stdin | `cat request.md \| prat cc -` |
| Redirected stdin | `cat request.md \| prat cc` |
| Text as a flag | `prat cx --prompt "review this change"` |

`-f PATH` and `--file=PATH` also read files, with `~` expanded in both; `--file -` reads stdin.
Text starting with a dash needs the `=` form, as in `prat cc --prompt=-leading-dash`. `--prompt -`
passes a literal dash. Without an explicit source, Pratfall reads redirected stdin; at a terminal,
it reports a missing prompt. With an explicit source (text, `--prompt` or `--file PATH`), Pratfall
neither reads nor inspects stdin, so an open stdin that never closes cannot hold up a run.

Every run needs a selector. Bare `prat` at a terminal prints help and exits 0; any other line
without a selector or management command, including `generate-notes | prat`, `prat --json` and
`prat --dry-run`, fails with `a selector is required; run 'prat --help'` (exit 2) without reading
stdin.

To send piped input together with an explicit prompt, ask for it with
[`--context -`](#include-context-files). Pratfall then reads stdin to end-of-file and places it
before the task under a `# Context: stdin` header:

```sh
prat cx "how many Rs in strawberry" | prat cx --context - "times 5"
git diff | prat cc --context - "Review these changes"
```

The `-` and `--file -` forms read stdin once, without adding a header or another copy of the input.

Prompts must be valid UTF-8, contain non-whitespace text, have no NUL bytes, and fit within the
selected agent's prompt limit (see below).
With `--edit`, the initial draft may be empty or whitespace-only; all other input checks still apply.
Otherwise, an explicit prompt must be valid on its own; the composed prompt, including context
blocks, must also fit within that limit.
Files must be regular files or symlinks to regular files. Invalid input fails with exit 2 before
an agent starts, and the message names the input: `standard input is empty or whitespace-only`,
`prompt file notes.md is empty or whitespace-only` or `--prompt is empty or whitespace-only`.
Relative file paths resolve from the invocation directory, independently of
`--cwd`.

The limit is the `max_prompt` setting: 4 MiB (4,194,304 bytes) by default, about a million tokens,
set in `[defaults]` or a profile (see [profiles](profiles.md#create-a-profile)). It guards against
accidental input such as a binary or a wrong file; the agent enforces its own context window.
Agents that read the prompt from stdin use `max_prompt` as is. [Agents that take the prompt as an
argument](agents.md#agents-that-take-the-prompt-as-an-argument) use the smaller of `max_prompt` and
the limit on that argument listed there. A command line the system still refuses, such as one
whose arguments and environment together pass its total limit, fails at launch with `prat: the
command line for 'gemini' is too long for the system (E2BIG)`, exit 1. A prompt in an argument,
context files and templates included, is visible to other local processes through the process list
(`ps`); keep secrets out of prompts sent to these agents.
`prat help NAME` and `--dry-run` show `max_prompt` and where it was set. An oversized prompt fails
before launch with its size, the limit and where the limit was set: `prompt is 5242880 bytes; the
limit is 4 MiB (built-in default); raise max_prompt to send more`, or, where the argument limit
applies, `prompt is 1100001 bytes; the limit is 1 MiB (Gemini takes the prompt as an argument)`;
on Linux, `the limit is 131062 bytes (Gemini takes the prompt as an argument; Linux limits one
argument to 128 KiB)`.
Pratfall reads stdin and
prompt files only up to the limit: when stdin overflows, it stops reading one byte past the limit
and reports `prompt is more than 4194304 bytes; …`. A size reported for a file covers the parts
composed when the check fired.
Reasonix, Vibe, Grok and Pi trim surrounding whitespace natively. Crush 0.98.1 adds two trailing
newlines to the original input. Pratfall supplies the same prompt bytes before these native changes.

## Apply a template

Define reusable prompts in the same global or local version-1 TOML configuration:

```toml
[templates.review]
prompt = "Review for bugs:\n\n$input"

[templates.summary]
prompt = "Summarize the current project."
```

```sh
git diff | prat cc -t review
prat --template=review cc --file request.md
prat cc --template summary
prat list templates
```

A template is a prompt for any agent or profile, chosen per run with `-t`. For a saved task, or to give a workflow step a prompt, use a
[profile with its own prompt](profiles.md#give-a-profile-its-own-prompt) instead.

Use `-t NAME`, `--template NAME`, or `--template=NAME` before or after the selector; given more
than once, the last one wins. Everything after `--` still belongs to the native agent. Unknown
template names fail before stdin is read. `prat list templates` lists names in sorted order with their parameters and FROM
(`global` or `local`); `--json` gives each template's prompt, parameters and source file.

`$input` and `${input}` substitute the base prompt: the explicit source, or redirected stdin when
there is none. `$$` produces one literal dollar sign. Other valid `$name` or `${name}` placeholders are
[prompt parameters](#fill-prompt-parameters); malformed dollar expressions are invalid, so use `$$`
wherever a literal dollar is needed.
Substitution happens once: dollar expressions in input text remain literal. Without an input
placeholder, a template appends nonempty base input after two newlines. Whitespace and line endings
are preserved.

A template can provide the complete task when no base input is supplied. Terminal, closed or
unavailable stdin and an empty implicit stdin stream count as absent input. Explicit empty sources
(`--prompt ''`, an empty file, or explicit `-`/`--file -` stdin) still fail; whitespace-only implicit
stdin also fails. The final rendered task must be nonempty, valid UTF-8, NUL-free and within the
agent's prompt limit. A template has no limit of its own beyond the 4 MiB config file cap; repeated
substitutions are checked against the final limit before allocating their expanded text. `--dry-run` uses the same rendered prompt.

### Fill prompt parameters

A template, or a profile with its own
[`prompt`](profiles.md#give-a-profile-its-own-prompt), can name parameters with `$name` or
`${name}`. A name starts with an ASCII letter or underscore, continues with ASCII letters, digits
or underscores, and is case-sensitive. `input` is reserved, and case variants such as `$Input` fail
configuration loading as likely typos. A name used twice is one parameter, listed in order of first
appearance by `prat list templates` and `prat list profiles`.

```toml
[templates.move]
prompt = "Move the code in $source into $target."

[profiles.remove-empty]
agent = "cc"
prompt = "Delete empty files under $folder."
```

```sh
prat remove-empty src
prat cc -t move old/ new/
prat cc -t move --param target=new/ --param source=old/
```

The active template is the one named by `-t`, which takes precedence over the profile's `prompt`;
otherwise it is the selected profile's `prompt`. Words after the selector fill the parameters in
order, and `--param NAME=VALUE` fills one by name, splitting at the first `=`. Both forms can be
mixed, but each parameter takes one value. Values are substituted literally and are never
expanded again.

With parameters, every word after the selector is a value, so free text goes through
`--prompt TEXT` or `--file PATH`, which fill `$input`. A lone `-` cannot be a value; use
`--param NAME=-` for a literal dash. `--param` is also the way to pass a value beginning with a
dash. After `--`, `--param` stays a native argument and is passed to the agent.

These fail with `invalid_arguments` before stdin is read, naming the template or profile:

- a missing, unknown or repeated parameter, or more words than parameters;
- `--param` without `NAME=VALUE` (including an empty `--param ""`), with an empty name, or for
  `input`;
- `--param` when the active prompt has no parameters or no template is active;
- an empty, whitespace-only, NUL-containing or non-UTF-8 value.

Without parameters, one word after the selector is the prompt, or `-` for stdin.
Unquoted words fail after configuration and selector resolution with a quoted suggestion:
`prat cc takes one prompt but got 3 words; quote it: prat cc 'explain this code'`. A word beside
`--prompt` or `--file`, or two of those flags, fails with `provide exactly one prompt source`
followed by what was given, such as `; got --file and a prompt word`.

`$input` works alongside parameters. With a `$input` placeholder, an explicit source or, without
one, redirected stdin fills it; without a placeholder, nonempty base input is appended as usual.
Parameter words are not a prompt source, so a loop over files should close stdin to keep Pratfall
from reading the loop's input as base input:

```sh
for dir in src tests; do prat remove-empty "$dir" </dev/null; done
```

A [workflow](workflows.md#fill-parameters) takes the same words and `--param` values for the
parameters of all its steps.

## Include context files

```sh
prat cc "Review this change" --context notes.md --context design.md
prat --context=notes.md cc -t review --file request.md
```

Repeat `--context PATH` or `--context=PATH` before or after the selector. Files are included in
argument order, including duplicates. Paths resolve from the invocation directory, independently
of `--cwd`, and `~` expands in `--context=PATH` too. Files must be local regular files (symlinks
to regular files are accepted), valid UTF-8 and NUL-free. Empty and whitespace-only context files
are allowed. Content bytes, including original line endings, are preserved.

`--context -` reads stdin as one more context block, in argument order with the files. It reads
to end-of-file with no time limit, because you asked for it; empty stdin gives an empty block.
Give it once, and not together with `-` or `--file -` as the prompt, which already read stdin.
With `--context -`, stdin is never the prompt, so the task comes from text, `--prompt`, `--file`,
a template or `--edit`. A file named `-` is `--context ./-`.

Each file adds `# Context: <JSON-quoted supplied path>\n\n<file bytes>\n\n` before the task, with
`~` expanded in the path, and stdin adds `# Context: stdin\n\n<stdin bytes>\n\n`; a quoted path
cannot collide with the unquoted `stdin` label. Labels use JSON escaping, including escapes for
non-ASCII characters and newlines. They are presentation labels, not a security boundary.
Context is added after template expansion and remains outside substitution. A context block does
not supply a missing task.

```sh
git diff | prat cc --context - "Review these changes"
git diff | prat cc --context - --context notes.md -t review
```

The agent's prompt limit covers the task, every context block and its label; Pratfall stops before
reading past it. `--dry-run` uses the same composition and validation.

## Edit the prompt

```sh
prat cx --edit
git diff | prat cc -t review --context notes.md --edit
git diff | prat cc --context - --edit
VISUAL='code --wait' prat cx -e "Review this draft"
```

`-e` or `--edit` opens the complete draft after stdin acquisition, template expansion and context
composition. You can start with no input or a blank draft, including an explicitly empty file or
an input-only template. The initial draft still must be UTF-8, NUL-free and within the agent's prompt limit, as must the
saved file. After the
editor exits successfully, the saved file must also contain non-whitespace text before an agent
can run. Saving by replacing the file is supported. The editor opens only once the agent's
executable is found on the `PATH` the run would use, so a missing agent fails with
`executable 'gemini' was not found` before you write a draft.

Pratfall selects the first nonblank `VISUAL`, then `EDITOR`, then `vi`. The command is split using
shell-style quoting and run as arguments without a shell; variables, pipelines and command
substitutions are not expanded. Relative editor paths and the editor's working directory use the
invocation directory, independently of `--cwd`. Configure a GUI editor's wait flag when needed.
The draft lives in a private temporary Markdown file, removed after success or failure.

The editor reads and writes `/dev/tty`, so redirected stdin remains prompt input and stdout
remains the final answer or JSON result. A controlling terminal is required. Pratfall gives the
editor foreground terminal ownership and restores ownership and terminal settings afterward. Editor
failures return a normalized error before agent execution; SIGINT, SIGTERM and SIGHUP return
`128 + signal` and terminate the editor's process group, escalating to SIGKILL after a bounded grace
period.
Repeated signals accelerate cleanup. Editor descendants in that group are cleaned up on completion.
Suspending the editor with Ctrl-Z suspends Pratfall with it, as `git commit` does; `fg` returns to
the editor with the draft intact.

Editing time is outside `--timeout`. `--edit` and `--dry-run` are incompatible and fail before any
prompt or context input is read. The flag can appear before or after the selector, before `--`.

## Extract code

```sh
prat cc -x "Write a Python function"
prat --extract cx "Write a shell script" --json
```

`-x` or `--extract` returns the body of the first fenced code block in the decoded answer.
The opening line must have zero to three leading spaces followed by at least three backticks
or tildes. An optional info string is allowed; backtick fences cannot have backticks in that
string. A closing line has zero to three leading spaces, the same fence character repeated at
least as many times, and only spaces or tabs afterward. Lines end at LF, CRLF or CR.

The first opening fence governs: if it is never closed, or no opening exists, the entire answer
is returned unchanged. A complete empty block produces empty output. Body indentation, whitespace
and line endings are preserved without dedenting. In text output, nonempty output gets a final LF
if it lacks one; empty output writes nothing. JSON `output` contains the exact extracted body.

Extraction applies to successful and failed runs, including partial answers. It changes only
`output`; errors, status, accounting, exit codes and native `--trace` remain unchanged. It has no
effect on a `--dry-run` preview. Like other run flags, it belongs before the native `--` boundary
and can appear before or after the selector.

## Set options and limits

Run options can appear before or after the selector and override supported profile fields:

```sh
prat cx --model gpt-5.6-luna --effort low "review this change"
prat cc --timeout 120 --cwd ../project "inspect this failure"
```

A flag that takes a value accepts `--flag VALUE` and `--flag=VALUE`. A value that starts with a
dash needs the `=` form: `--model --dry-run` fails with `--model requires a value; '--dry-run' is
not a value; write --model=--dry-run if it is` before anything launches, so a flag can never be
taken as the value of the one before it. A lone `-` is still a value, as in `--file -`, and so is a
negative number after `--timeout`, `--max-turns` or `--max-budget-usd`, which then fails the range
check: `--timeout '-1': expected a positive number, 0 or none`.

`prat SELECTOR --help` (or `-h`) describes the selector, then prints the usage line and the run
options that selector takes: the run options its agent supports for an agent, alias or profile
(the same options shell completion offers after it), and only the workflow options for a
workflow. An agent is described by the settings it supports and a SETTING, VALUE, ORIGIN table of
its resolved defaults; a profile by its agent, FROM (as in
[`prat list`](profiles.md#inspect-and-validate)) with the file path, `extends`, parameters and
that table of its resolved settings. `prompt`, `instructions` and any value too long for the table
show `(below)` and are printed in full after it. A workflow is described by
its FROM, parameters, `parallel: false` when set, and a STEP, PROFILE, AFTER, OPTIONS table. It exits 0 without
reading a prompt or launching anything. Other arguments are ignored, except `--config` for the
lookup; `--help` after `--` stays a native argument, and `--prompt=--help` is a prompt.
`prat help SELECTOR` prints the same page, `prat help CMD` prints `prat CMD --help`, and
`prat help` alone prints `prat --help`. Add `--json` to any of these forms for the page as one
object, with each setting's origin and whether the selector's agent supports each run option; see
[help pages](json.md#help-pages).

| Control | Flags and behavior |
| --- | --- |
| Model and effort | `--model`, `--effort`; support depends on the agent. [Cursor](agents.md#cursor) saves the model as its default for later sessions, and Pratfall warns on stderr when a run sets one. |
| Provider | `--provider openrouter` routes the run through OpenRouter on Claude Code, Codex, OpenCode, Kilo, Pi, OpenClaw, Goose and Hermes; other agents refuse it. See [providers](agents.md#providers). |
| Fast mode | `--fast` or `--no-fast` for Claude, Codex and Amp. Omitting both preserves native settings; when both are given, the last one wins. |
| Execution deadline | `--timeout SECONDS`; defaults to 3600 seconds. `--timeout none` or `--timeout 0` runs with no deadline (as with `timeout(1)`); the preview then shows `timeout: none`, and JSON `"timeout": 0.0`. Negative numbers, `inf` and `nan` are rejected. |
| Native budgets | `--max-budget-usd`, `--max-turns`; support and counting depend on the agent. |
| Working directory | `--cwd PATH`; changes the agent's directory, not prompt-file resolution or config discovery. |
| Configuration | `--config PATH`; selects a local file to merge over global config. |

See [agent controls and limitations](agents.md#shared-controls-and-limitations) for budget
semantics and [profiles](profiles.md) for configuration merging. Native limits retain the agent's
counting and overshoot behavior. Hermes `--run-budget` controls native wrap-up time;
Pratfall's `--timeout` remains the outer deadline.

## Pass native arguments

Put native options after `--`:

```sh
prat cx "inspect this change" -- --sandbox read-only --ephemeral
prat cc "make the requested edit" -- --permission-mode acceptEdits
prat cx --effort high "review this" -- -c shell_environment_policy.inherit=all
```

These arguments are appended after the profile's `native_args`, so a profile's native flags stay
in place; select another profile to run without them. Any native flag passes except the ones that
would break Pratfall's run: its prompt, output format, interactive mode, session, working directory,
and the native flags behind its model, effort, fast mode, budget and other run options. An unknown
long flag that abbreviates a controlled one, such as `--out` for `--output-format`, counts as
controlled.

Pratfall knows the value count of each agent's documented flags, so `--sandbox read-only` works.
For any other flag it cannot tell a value from a stray word, so an unknown flag is passed as one
token and its value is joined with `=`, as in `--some-flag=value` (or `-xVALUE` for a short flag).
A bare word that is not a known flag's value is rejected rather than sent on, because an agent may
read it as part of the prompt:

```text
prat: arguments after --: Codex native argument 'bar': positional arguments are not accepted; if it is the value of --foo, write --foo=bar
```

Response files (`@file`) and a second `--` are rejected too. Codex's `-c` / `--config`
overrides are accepted; only the individual keys Pratfall sets are rejected, and only while the
matching public option is active. See [agent-specific options](agents.md#native-behavior) and the
[Codex configuration contract](../reference/codex.md#configuration-overrides-verified-2026-09-19).
A controlled option can still be supplied through a trusted
[command wrapper](profiles.md#configure-commands-and-wrappers).

Pratfall preserves native permission defaults and inherits authentication and settings. It does not
install agents, log in, or edit native configuration.

## Preview a run

```sh
prat cx "review this change" --dry-run
```

`--dry-run` reads and validates the prompt, checks that the agent's executable is found on the
`PATH` the run would use (the profile's `env` included), then prints the resolved command without
launching it. A run makes the same check at the same point, before it opens an `--edit` editor or
launches the agent. A missing executable fails with `executable 'gemini' was not found` and exit
127, and one that cannot be executed with 126.
For OpenCode the preview still runs `opencode --version`, because its command depends on the
installed major version; a probe that fails stops the preview the same way it stops a run, and a
missing `opencode` fails with the same `executable 'opencode' was not found` as other agents.
For an agent that reads stdin, the text preview ends with a `prompt:` line followed by the stdin
text as it would be sent, after its byte count; an agent that takes the prompt as an argument shows
it inside `command:` instead. Control characters other than newline and tab, and bidirectional
controls, are shown escaped (`\x1b`, `\r`, `\u202e`) so the preview cannot drive the terminal;
`--json` keeps the exact text:

```text
$ git diff | prat cc -t review --dry-run
command: claude -p --output-format json
cwd: /home/u/repo
timeout: 3600s
max_prompt: 4 MiB (built-in default)
fast: native
stdin: 37 bytes
prompt:
Review for bugs:

diff --git a/x b/x
```

Add `--json` for a machine-readable preview: `prompt` holds the composed prompt the agent receives,
for every agent, beside `stdin_bytes` and `max_prompt`
(`{"argv": [...], "max_prompt": 4194304, "stdin_bytes": 37, "prompt": "Review for bugs:\n\n…"}`). When an adapter overrides child environment
variables, JSON includes an `env` object containing only those overrides; the text preview shows
an equivalent `env NAME=VALUE command` invocation. Inherited environment values are not printed.
Variables from a profile's [`env`](profiles.md#set-environment-variables) appear by name only: an
`env: NAME, NAME` line in text, and `env_names` in JSON.

## Watch progress and diagnostics

Final output goes to stdout; progress and diagnostics go to stderr. With `--json`, stdout contains
one [result object](json.md).

When stderr is a terminal, Pratfall marks the start and end of a successful run with two lines of
its own:

```text
prat: launching Claude Code
prat: Claude Code finished in 1.5s
```

Durations here, on `--progress` lines and in completion notifications read as `41ms`, `1.5s`,
`4m 12s` or `1h 2m 5s`, rounded half up. A failed run ends with its closing line
instead of the finish line (see below). When stderr is a file, a pipe or a log, the launch and
finish lines are left out, so `2>>nightly.log` collects only the agent's own stderr and Pratfall's
error messages and warnings. `--progress` prints them regardless, together with its activity
lines.

| Flag | What appears on stderr |
| --- | --- |
| `--progress` | Elapsed time and activity categories such as reasoning, tool use, and answering. |
| `--trace` | Captured native stdout, including any native payload text. |

Progress updates contain category labels only, with at most one update per second and a heartbeat
at least every five seconds. `--progress` applies to one run and cannot be saved in a profile.
A slow stderr reader can cause progress lines to be dropped in this mode, so they do not delay the
agent deadline. After the agent exits, its stderr, the trace and the closing line wait up to a
second for the reader; whatever still does not fit is dropped, and stderr ends with
`prat: stderr output truncated; the reader did not keep up`. Trace can show only what the native
CLI emits.

On a nonzero native exit, the agent's own stderr is already on the terminal, so the closing line
names only the status, how long the run took, and any failure the agent reported in its output,
which appears nowhere else:

```text
prat: Codex exited with status 1 after 14ms
prat: Claude Code exited with status 1 after 38ms; Not logged in · Please run /login
```

Every other failure, such as an agent killed by a signal, an interrupted run or a failure the
agent reported with a zero exit, ends the same way, for example
`prat: Claude Code died from SIGKILL (signal 9) after 4m 12s` or
`prat: Claude Code reported an error after 16ms; Not logged in · Please run /login`. A timeout
names the limit instead of repeating the time: `prat: Claude Code exceeded the 600 second timeout`,
or, when the agent reports the timeout itself, its text: `prat: Gemini reported a timeout; Request
timed out`. An agent that could not be started has no duration:
`prat: cannot start executable '/usr/local/bin/codexwrap': no such file or directory` (a wrapper
whose `#!` interpreter is missing). The closing line is
printed on a pipe too. With `--json` it is printed only after a launch line, on a terminal or with
`--progress`: a run that printed a launch line always ends with a closing line, success or
failure, unless its stderr was truncated (see above). A piped `--json` run prints none and keeps
`duration_ms`.

The reported failure on that line is limited to 4,096 characters plus a truncation marker.

With `--json`, `error.message` includes captured stderr followed by the adapter's recognized
provider error, with identical diagnostics included once. The combined diagnostic is limited to
4,096 characters plus a truncation marker. These diagnostics can contain native payload text;
inspect them before sharing.

For a failed Goose startup, for example, a missing credential reported as plain text on stdout
appears in the error message. Use `--trace` to inspect other unrecognized stdout diagnostics, and
`--dry-run` to see the resolved native command without running it:

```sh
prat goose 'Reply with exactly PRAT_OK.' --trace --json
prat goose 'Reply with exactly PRAT_OK.' --dry-run
```

For stdin-based agents such as Goose, the preview ends with the exact text sent on stdin
(`prompt:`); pipe it to the displayed command to reproduce the run directly.

### Colour

On a terminal, the `prat:` label of an error line is red and of a warning line yellow; the rest of
the line, and every other line, stays plain. Setting `NO_COLOR` to a non-empty value or
`TERM=dumb` turns colour off. Setting `CLICOLOR_FORCE` to any value other than `0` turns it on when
stderr is a file or a pipe. `NO_COLOR` and `TERM=dumb` take precedence over `CLICOLOR_FORCE`.

## Get a completion notification

Pratfall asks the terminal emulator for a desktop notification after a run, on by default.

A notification fires only when all of these hold: `notify` is not disabled, the agent was
launched (not `--dry-run`, and not a validation or config error before launch), the final status
is not `interrupted`, stderr is a terminal, and the run took at least `notify_after` seconds
(10 by default). It is written to `/dev/tty` after the result has already reached stdout; any
failure to write it is silent and never changes output or the exit code.

Disable it with `--no-notify` for one run, or `notify = false` in `[defaults]` of the global
config, a `.pratfile`, or a profile; `--notify` turns it back on for one run. When `--notify` and
`--no-notify` are both given, the last one wins.

`notify_method` and `notify_after` are config-only settings, resolved with the same
CLI → profile → local defaults → global defaults precedence as other options:

```toml
[defaults]
notify_after = 30

[profiles.simple]
notify_method = "osc777"
```

`notify_method` is `"auto"` (default), `"osc9"`, `"osc777"`, `"osc99"`, or `"bel"`. `notify_after`
is a non-negative number of seconds; `0` notifies on every run.

Under `"auto"`, the terminal emulator decides which escape sequence Pratfall sends:

| Terminal | Sequence |
| --- | --- |
| iTerm2 | OSC 9 |
| Ghostty, WezTerm, Warp, foot, Konsole 23.04+ | OSC 777 |
| kitty, VS Code 1.110+ (in-app terminal), Zellij | OSC 99 |
| Terminal.app, GNOME Terminal and other VTE terminals, Ptyxis, Alacritty, Windows Terminal, JetBrains terminals, and unrecognized terminals | BEL |

iTerm2 and WezTerm show the notification while focused by default; kitty shows it only while
unfocused.

Inside tmux, set `set -g allow-passthrough on` or the notification is dropped silently. Inside
GNU screen, Pratfall wraps the sequence automatically and no configuration is needed. Over SSH,
detection sees only the variables the session forwards: usually `TERM`, plus iTerm2's
`LC_TERMINAL` where `LC_*` is forwarded. Set `notify_method` explicitly when those are not enough.

## Handle timeouts and failures

Pratfall validates configuration, template names, prompt parameters, native options, and `--cwd`
before reading input. It waits for EOF before starting the execution timeout. Closed or
unavailable stdin is an input error when stdin is explicitly requested or no other prompt source
or template is supplied. With a template or `--edit` and no explicit source, it counts as absent
input. SIGINT, SIGTERM or SIGHUP during input acquisition exits with `128 + signal` without
launching an agent.

SIGINT, SIGTERM and SIGHUP during a run stop the agent's process group and exit with
`128 + signal` and status `interrupted`, so closing the terminal stops the agent too. A signal that
was already ignored when `prat` started stays ignored, so `nohup prat …` survives a hangup.

A run that exceeds `--timeout` is stopped and exits 124. Every exit code Pratfall uses, with or
without `--json`, is listed under [exit codes](#exit-codes).

A failed or timed-out run can leave edits in the working directory. Pratfall does not retry, roll
back edits, or fall back to another agent or model. A manual rerun starts a fresh invocation.

Failed results can retain partial output and accounting. Diagnostic write failures trigger
process-group cleanup while preserving final output and accounting. JSON reports `output_io_error`
unless a timeout, interruption, or runner error takes precedence. Unexpected failures report
`internal_error`; after a result has reached stdout, the failure is reported only on stderr. See
[JSON errors and partial results](json.md#errors-and-partial-results) for the full contract.

### Recover from a failed run

What you see tells you where to look:

| What happened | What you see | Fix |
| --- | --- | --- |
| A config file has a mistake, such as `agnt = "cc"` | Every run, `prat list`, `prat help NAME` and `prat config validate` fail with exit 2, naming the file, the table and the field, with a near match: `profiles.a: unknown field 'agnt'; did you mean 'agent'?` `prat doctor` still works: it prints the error under `Config`, lists the installed agents and exits 2. | Edit the file, then run `prat config validate`. |
| One profile sets something its agent does not support, such as `max_turns` on Codex | Only a run of that profile fails, exit 2, naming the file, the profile and the field. Other profiles and `prat list profiles` keep working. `prat config validate` lists every such problem in one run. | Fix the profile; see [inspect and validate](profiles.md#inspect-and-validate). |
| Ctrl-C | The agent's whole process group stops and Pratfall exits 130; see [handle timeouts and failures](#handle-timeouts-and-failures). | Run it again; Pratfall keeps nothing between runs. |
| The agent is not logged in | The agent's own message appears once on stderr, then Pratfall's closing line, and the exit code follows the agent's status as [exit codes](#exit-codes) describes. `--json` has `status: "error"` and `error.code` `native_exit`. | Log in with the agent's own CLI; Pratfall never logs in for you. |
| The agent's CLI was removed or is not on `PATH` | Exit 127, `executable 'gemini' was not found`, and with `--json` `error.code` `executable_not_found`; 126 when it exists but cannot be run. | Reinstall the agent, or fix `command` in `[agents.NAME]`; `prat doctor` lists what is installed. |

Exit 2, 126 and 127 mean the agent never started. After any other failure it may have edited the
working directory; Pratfall does not roll edits back. See [exit codes](#exit-codes).

## Exit codes

Pratfall exits with one of these codes, with or without `--json`:

| Exit code | Meaning |
| --- | --- |
| 0 | The run succeeded, or a help page or management command finished without a problem. |
| 1 | The agent exited with status 1 or with a status that collides with a Pratfall code (see below); or the run failed in another way: the agent reported an error in its output, its output broke the agent's protocol or an [output limit](#output-limits), the agent could not be started for another reason, or I/O or Pratfall itself failed. |
| 2 | The command line, input, configuration or native arguments were rejected, or the `--edit` editor failed; the run stopped before its agent launched. |
| 124 | The run exceeded `--timeout`, or the agent reported a timeout of its own. |
| 126 | The agent's executable was found but cannot be executed. |
| 127 | The agent's executable was not found, or `prat doctor` found no installed agent. |
| 128 + N | Pratfall received signal N and stopped the run (129 for SIGHUP, 130 for SIGINT, 143 for SIGTERM), or the agent died from signal N on its own, such as 137 for SIGKILL. |
| Any other | The agent exited with that status. |

Pratfall exits with the native status, except that 2, 124, 126, 127 and 128 and above exit 1, so
those codes keep their Pratfall meaning; `--json` reports the original in `native_exit_code`. An
agent that exits 3 makes Pratfall exit 3, and one that exits 2 makes it exit 1. With `--json`,
`error.code` tells apart the failures that share an exit code;
[JSON errors](json.md#errors-and-partial-results) lists each code with its exit code. A
[workflow](workflows.md#failure-and-interruption) exits with the code of its first failed step, or
`128 + signal` when it is interrupted.

## Use Pratfall in scripts and CI

A script reads the result from stdout and the outcome from the exit code, and never needs a
terminal:

```sh
out=$(prat simple --json "summarize the changelog")
echo "$out" | jq -r '.status, .error.code'
```

- `--json` prints one [result object](json.md#run-results). Branch on `status` and, for a failure,
  `error.code`; [JSON errors](json.md#errors-and-partial-results) lists the codes.
- Without `--json`, the exit code alone says what failed: Pratfall refused the request (2), the
  agent could not be started (126, 127), the run timed out (124), was interrupted or the agent was
  killed by a signal (128 + signal), or the run failed (1 or the agent's own status); see
  [exit codes](#exit-codes) for how a native status is mapped. With `--json`, `status` tells an
  interruption from a signal death.
- A cron job or CI step does not wait for input it was not given. With a text, `--prompt` or
  `--file PATH` prompt, Pratfall never reads stdin, even when it is open and silent; it reads stdin
  only when it is the sole prompt source or `--context -` asks for it.
- `git diff | prat cc -t review` passes the diff as the template's input;
  `git diff | prat cc --context - "review"` puts it first as a context block, then the prompt.
- With stderr redirected to a file or a pipe, the launch and finish lines and the completion
  notification are left out; the agent's own stderr and Pratfall's errors and warnings remain.
- `--timeout 120` stops a stuck agent after 120 seconds and exits 124. Set it for unattended runs,
  since the default is 3600 seconds.
- A mistyped value flag, as in `prat cc --model --dry-run "…"`, is a usage error and nothing
  launches.
- With only an OpenRouter key, `provider = "openrouter"` and an OpenRouter `model` in a profile, or
  `--provider openrouter --model MODEL`, run a supporting agent through OpenRouter. Which agents
  support it, and which need `OPENROUTER_API_KEY` set before launch, is under
  [providers](agents.md#providers).

## Log every run

Set `PRATFALL_RUN_LOG` to a file and Pratfall appends one JSON line to it for every run it
executes:

```sh
export PRATFALL_RUN_LOG=~/.local/state/pratfall/runs.jsonl
prat cx "review this change"
tail -n 1 ~/.local/state/pratfall/runs.jsonl | jq -r '.native_session_id'
```

The log is off when the variable is unset or empty. It has no flag or config key. `~` is expanded, a
relative path starts at the directory `prat` was called from, and missing parent directories are
created. A new file and new directories are accessible only to you (modes `0600` and `0700`).
Workflow steps and `prat` runs started by an agent inherit the variable; use an absolute path so
they all write to the same file.

A line holds metadata only. Prompts, answers, error messages, command lines and environment
variables are never written.

| Field | Meaning |
| --- | --- |
| `schema_version` | `1`. |
| `started_at`, `finished_at` | UTC times in ISO 8601, such as `2026-12-30T09:15:02.417Z`. |
| `agent` | The agent's canonical name, such as `codex`, also for an alias or a profile. |
| `profile` | The profile that was run, else `null`. |
| `model` | The model that was requested, else `null`. |
| `reported_models` | The models the agent reported; empty when it reported none. |
| `native_session_id` | The session ID, as in [JSON output](json.md#models-usage-and-cost), else `null`. |
| `status` | `success`, `error`, `timeout` or `interrupted`. |
| `exit_code` | The run's [exit code](#exit-codes). A failure to write the result to stdout comes later and is not reflected here. |
| `native_exit_code` | The agent's own exit status, else `null`. |
| `native_signal` | The name of the signal the agent died from, such as `SIGKILL`, else `null`. |
| `error_code` | The [error code](json.md#errors-and-partial-results), else `null`. |
| `duration_ms` | How long the run took, in milliseconds. |

A workflow writes one line per executed step and none for itself. A run that fails while its agent
is being started is logged with status `error`. Dry runs, management commands and requests that
Pratfall rejects before launch are not logged.

The line is written after the result has reached stdout. Concurrent runs take turns with a lock on
the file, so their lines never mix. A log that cannot be written, or stays locked for two seconds,
changes neither the result nor the exit code; one warning goes to stderr:

```text
prat: cannot write run log /var/log/runs.jsonl: permission denied
```

Pratfall never rotates or trims the file.

## Output limits

Streaming output from Codex, Copilot, Antigravity, OpenCode, Kilo, Warp, Qwen, Amp, Kimi Code and
Pi is decoded as it arrives. Other JSON and text adapters retain complete stdout.

| Output | Limit |
| --- | --- |
| Individual streaming event and retained answer/protocol state | 8 MiB each |
| Retained logical records | 16,384 |
| Complete stdout for non-streaming adapters | 8 MiB |
| Trace copy of a streaming adapter's stdout | 8 MiB, then truncated |
| Native stderr | 2 MiB |

Discarded streaming events have no cumulative output limit, so a long run with many small events
can exceed 8 MiB in total. With `--trace`, the stderr copy stops at 8 MiB and ends with
`prat: trace truncated at the 8388608 byte limit`; the run itself is unaffected. Crossing any other
limit fails the run and cleans up the owned process group.

## Include extra directories

```sh
prat cx --add-dir ../shared --add-dir "../other project" "review the integration"
```

`--add-dir PATH` is repeatable before or after the selector. It replaces profile/default
`add_dirs` with the supplied list, preserving order and duplicates. Relative CLI paths use the
invocation directory, independently of `--cwd`; config paths use their defining file's directory.
`~` expands to the user's home. Symlinks and `..` retain filesystem traversal semantics.
Spaces and leading dashes in names are supported; a name that starts with a dash needs the `=`
form, as in `--add-dir=-directory`.

The selected paths must exist as directories, including for `--dry-run`. Unsupported settings,
native flag collisions and invalid directories fail before prompt files, stdin, context or editor
input is acquired. Directory contents are read by the native agent; paths are not snapshots.
`prat list`, `prat help` and `prat config validate` do not inspect those directories.

[Extra directories](agents.md#extra-directories) lists each agent's native flag, its access scope
and the directory names it rejects.
Native directory flags after `--` are accepted when public `add_dirs` is absent or empty;
combining them with a nonempty public list is an error, including Qwen's `--add-dir` alias.

Selected directory paths are canonicalized through the filesystem before native argv is built.
This preserves symlink/`..` targets even when a native parser would otherwise collapse `..`
lexically. Config inspection retains the joined source spelling and does not inspect targets.

## Append instructions

```sh
prat cc --instructions "Cite file paths in the answer" "review this change"
prat cx --instructions-file rules.md "review this change"
```

[Appended instructions](agents.md#appended-instructions) lists the agents that accept them and
each one's native flag. Choose exactly one form per invocation or config table. The text is native
instruction content, separate from the task prompt, templates and context files; instructions alone
do not supply a task. Pratfall preserves built-in guidance. Native settings files are never changed.

Text and file content must be nonempty UTF-8 without NUL bytes and at most **1 MiB (1,048,576
bytes)**, independently of the agent's prompt limit. Whitespace-only content is rejected. Pratfall
preserves newlines and all accepted text exactly. It reads the winning file once, with a bounded
read from a regular file, before acquiring prompt stdin or starting an editor. Missing,
unreadable, nonregular, oversized and invalid UTF-8 files fail with the setting's source.
Unsupported settings and conflicting native arguments fail before reading the instruction file.

CLI file paths resolve from the invocation directory, independently of `--cwd`; config file
paths resolve from the defining config's directory. `~` expands, and symlink/`..` traversal keeps
filesystem semantics. Shell syntax and variables in instruction text are literal data.
Only the selected winning file is read; see [override rules](profiles.md#appended-instructions).
`--dry-run` reads and validates it and displays the native argument containing its contents.

Every supporting adapter passes the prepared content in native argv, so other local processes can
read it through the process list (`ps`), including the contents of `--instructions-file`.
Operating-system argument-size limits can be lower than Pratfall's input limit.
The native flags in the [appended instructions](agents.md#appended-instructions) table are
accepted after `--` or in `native_args` when neither public instruction form is active; combining
them with public instructions is an error.

## Limit tools with native arguments

Tool names differ on every agent, so Pratfall has no tool flag of its own. Pass the agent's own
flags after `--`, or keep them in a profile's `native_args`:

```sh
prat cc "review this checkout" -- --tools=Read,Grep --disallowedTools='mcp__*'
prat qwen "summarize the README" -- --core-tools=ReadFileTool --exclude-tools=ShellTool
prat droid "review this checkout" -- --only-tools=Read,Grep
```

| Agent | Allow only | Exclude | Values |
| --- | --- | --- | --- |
| Claude | `--tools` | `--disallowedTools` | Built-in names such as `Read`; deny rules such as `Bash(rm *)` |
| Qwen | `--core-tools` | `--exclude-tools` | Native names and aliases such as `ReadFileTool` |
| Copilot | `--available-tools` | `--excluded-tools` | Model-visible native tool names |
| Droid | `--only-tools` | `--remove-tools` | Native tool IDs, which depend on the model (`droid exec --list-tools`) |
| Vibe | `--enabled-tools` | `--disabled-tools` | Exact names, globs, or `re:` regular expressions |
| Pi | `--tools` | `--exclude-tools` | Built-in, extension and custom tool names |

Native caveats still apply. Claude's `--tools` does not remove MCP tools, and `EndConversation`
can remain while another tool is available; see the
[Claude contract](../reference/claude.md#tool-availability-verified-2026-09-18). Qwen's schema tool
bypasses `--core-tools` but obeys `--exclude-tools`; see the
[Qwen contract](../reference/qwen.md#tool-availability-verified-2026-09-18). Vibe applies its
exclusions after the allowlist. Quote patterns to protect them from your shell.

## Select a native agent

Some agents select a native agent or persona with their own `--agent` flag;
[native agent selection](agents.md#native-agent-selection) lists them and their caveats. Pass it
after `--`, or keep it in a profile's `native_args`:

```sh
prat cc "review this change" -- --agent=reviewer
```

The Pratfall selector still chooses the backend or a Pratfall profile. Pratfall does not discover
names, create agent definitions, or check that a name exists; the native CLI resolves it. Selecting
a persona can change native instructions, models, tools and permissions, including whether tool
calls are approved automatically.

## Name the session

```sh
prat cc --session-id "$(uuidgen)" "review this change"
```

`--session-id ID` sets the native session id before the run starts. Claude Code and Grok support
it, each mapped to its own native flag; Pratfall requires only a nonblank, NUL-free UTF-8 string and
leaves format rules to the native CLI. Other agents reject the setting.

Use a freshly generated UUID. Claude and Grok both document the value as naming a *new* session
and require a UUID, so reuse fails natively.

Supply one when the caller needs the native transcript. An agent that reports its session in the
result is read back into `native_session_id`, but a run that is killed, times out, or dies before
emitting a result reports nothing — and that is exactly when a transcript is worth reading. A
requested id is echoed in `native_session_id` on those runs, so the path stays derivable. When
both exist the reported value wins, since it is what the agent actually used.

Both sides are declared per agent by `prat list agents --json` as `session_id` and
`reports_session_id`. Which agents accept a requested id, which report one, and why some similarly
named native flags are excluded, is in [session ids](agents.md#session-ids). Claude's native
`--name`, accepted as a passthrough, is a separate thing: a human label for the resume picker, not
the id.

Native `--session-id` stays reserved and conflicts with the public flag. Unsupported public
selection fails before prompt input or editor startup.

## Native attachments

```sh
prat cx --attachment screenshot.png --attachment detail.png "compare these screenshots"
prat hm --attachment photo.jpg "describe this image"
prat cp --attachment report.pdf "summarize this document"
prat oc --attachment source.py "review this file"
```

`--attachment PATH` is repeatable before or after the selector and replaces inherited `attachments`.
Order and duplicates are preserved. CLI paths use the invocation directory, independently of
`--cwd`; config paths use their defining file's directory. Home expansion is supported. Spaces,
Unicode and leading dashes are literal (`--attachment=-image.png`); Codex rejects commas because its
native image flag splits them. Restrictions also apply to the canonical target of a symlink.
Pi rejects Unicode spaces that its native path resolver converts to ASCII spaces; see the
[exact character list](../reference/pi.md#attachments). Pi reads recognized images natively and
wraps other attachments as text in its prompt.
Hermes accepts one image; multiple attachments fail before prompt acquisition.

Attachments supplement a task supplied through normal prompt input, a template or the editor.
They do not supply a task themselves, prepend text or consume stdin. Redirected stdin still follows
the usual prompt composition rules. `--attachment -` names a local file called `-`.

The files must be local, regular and readable; Pratfall does not decode or snapshot them, so native
agents read them later as they are then. Pratfall imposes no attachment size cap: native format,
image-capable model and payload limits apply, and a recognized filename extension does not establish
valid content. `--dry-run` performs the same local checks without launching an agent; only
OpenCode's version probe runs.

Native equivalents after `--` are accepted when the public attachment array is absent or empty.
An active public list rejects equivalent native options, including Codex `-i` and OpenCode/Kilo `-f`.

## Request schema output

```sh
prat cc --schema answer.schema.json "Summarize the project's public APIs"
prat cc --schema answer.schema.json --json "Summarize the project's public APIs"
```

Claude, Codex and Qwen support `--schema PATH` and the `schema` profile/default setting. The native agent
receives the validated schema and enforces its own JSON Schema dialect and keyword support.
Pratfall does not validate answers against the schema, fetch `$ref` URLs, or retry failed output.
Claude uses draft-07 validation; `format` is an annotation. Native versions before 2.1.205 could
silently ignore invalid schemas; Pratfall still rejects a claimed success without structured output.
Qwen requires v0.24.0 or newer for schemas; ordinary v0.23 output remains supported. Pratfall does
not probe versions automatically. Qwen roots must accept objects and cannot use root `$ref`; wrap a
reference in `allOf`. Pratfall rejects obvious nonobject roots; uncertain composition and dialect
validation remain native. Explicit tool excludes and native permission denials still apply to
Qwen's synthetic `structured_output` tool, even if they prevent a schema answer.

The selected schema must be a regular UTF-8 JSON file, at most 1 MiB, with an object or boolean
root. Pratfall rejects duplicate keys, nonfinite numbers, numeric literals wider than 128 bytes,
unpaired Unicode surrogates and nesting beyond 64 containers. These checks validate safe JSON
transport, not the native dialect. Paths resolve from the invocation directory, independently of
`--cwd`; config paths resolve from the defining file. Only the selected winning file is read,
before prompt acquisition. Config listing and validation never open schema files.

The final `output` string contains compact JSON, including for scalar answers. With `--json`,
`structured_output` contains the parsed answer too. JSON null, false, zero, empty strings, arrays
and objects are valid present answers. Missing or malformed required output is a protocol error;
native errors, timeouts and interruption retain their precedence and safe partial output.
The encoded structured value and output string both count toward the 8 MiB retained-state budget.

`--extract` cannot be combined with schema output, including an inherited schema. An active public
schema conflicts with the corresponding native flag: Claude `--json-schema` or Codex
`--output-schema`. Native-only passthrough remains accepted for these two without activating
Pratfall's schema decoder. Qwen's native `--json-schema` remains reserved.

Each agent's native transport and the part of its output that counts as the answer are listed
under [schema output](agents.md#schema-output). An inline transport is subject to the operating
system's argv-size limit, which may be lower than the file limit; a file transport reads a private
snapshot of the validated original bytes, removed after execution and decoding. Dry runs show the
original schema source and replace the temporary transport path with a label. Interim text before
the answer is ignored, and previous turns are never joined for schema parsing. A later failed or
malformed final answer remains a failure, with the latest safe structured partial retained where
available.
