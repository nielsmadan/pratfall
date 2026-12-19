# Profiles and configuration

A profile saves an agent and its settings under a reusable name. Store profiles globally for use
across projects, or locally in a project's `.pratfile`.

- [Create a profile](#create-a-profile)
- [Define prompt templates](#define-prompt-templates)
- [Give a profile its own prompt](#give-a-profile-its-own-prompt)
- [Choose a config file](#choose-a-config-file)
- [Merge global and local settings](#merge-global-and-local-settings)
- [Extend a profile](#extend-a-profile)
- [Configure commands and wrappers](#configure-commands-and-wrappers)
- [Inspect and validate](#inspect-and-validate)
- [Extra directories](#extra-directories)
- [Appended instructions](#appended-instructions)
- [Pi profiles](#pi-profiles)
- [Tool availability](#tool-availability)
- [Upgrade existing profiles](#upgrade-existing-profiles)
- [Notifications](#notifications)

## Create a profile

Create a starter config, then edit it:

```sh
prat config init
prat config path
```

The starter has only `version = 1` live. Commented blocks, each with a one-line explanation, show
`[defaults]`, an example profile with `model`, `effort`, `provider` and `env`, a profile that
`extends` it, a template and an `[agents.NAME]` wrapper; uncomment what you need.

Both global and local files use the same TOML format:

```toml
version = 1

[defaults]
timeout = 3600

[profiles.simple]
agent = "codex"
model = "gpt-5.6-luna"
effort = "low"
```

Use the profile name as the selector. Flags override its settings for one run:

```sh
prat simple "review this change"
prat simple --effort high "investigate this failure"
```

Each profile requires an `agent`, given as a [full name or alias](agents.md). Optional fields are
`model`, `provider`, `effort`, `fast`, `timeout`, `max_prompt`, `native_args`, `add_dirs`, `attachments`, `instructions`,
`instructions_file`, `prompt`, `schema`, `session_id`,
`notify`, `notify_method`, `notify_after`, `command_prefix`, `env`, and the agent's supported
budget fields (`max_budget_usd`, `max_turns`).
Use `[defaults]` for shared settings. `timeout` is in seconds and defaults to 3600; `timeout =
"none"` or `timeout = 0` turns the deadline off, and like any value it overrides lower layers, so
`--timeout 600` on the command line restores one.

`max_prompt` is the largest prompt prat sends, 4 MiB by default (about a million tokens). Give it
a positive byte count or a string with a `k`, `m` or `g` suffix in 1024 units, either case
(`"512k"`, `"16m"`); `0`, `"none"`, negatives and fractions fail naming the file, key and value.
Agents that take the prompt as an argument stay capped at 1 MiB. Raise it for a long-context
profile, or lower it to stop an accidental paste to a small model:

```toml
[profiles.long-review]
agent = "claude"
max_prompt = "16m"
```

Values in `[defaults]` reach every agent a run selects, through a profile or a bare agent alias. A
value that agent cannot take fails that run: prat rejects an unsupported setting or a reserved
native argument before launch, and a model the agent does not know fails in the agent. An
OpenRouter `provider/model` default, for example, suits OpenCode, Kilo, OpenClaw and Pi, not
Claude or Codex.

`provider = "openrouter"` runs the profile through OpenRouter; `model` is then an OpenRouter id
such as `openai/gpt-6.2-sol`. Eight agents support it, each through its own mechanism; see
[providers](agents.md#providers). In `[defaults]` it reaches every agent, so a run of an agent
without provider support fails.

`fast` accepts `true` or `false` for Claude, Codex and Amp. Both values override the native
setting (Amp's execute mode already starts in Standard, so `false` adds nothing); omitting the
field preserves it. Other agents reject either value.

## Define prompt templates

`[templates.NAME]` defines a reusable prompt independently of any agent or profile. Its only field
is the required, nonempty `prompt` string. Names start with a letter or digit, followed by letters,
digits, underscores or hyphens. Template names have their own namespace: a template can share a
name with a profile, agent or management command.

```toml
[templates.review]
prompt = "Review this change:\n\n$input"
```

Select it with `prat simple -t review --file change.diff`. `$input`, `${input}` and `$$` have fixed
meanings; case variants of `input` such as `$Input` are rejected, and any other valid `$name` or
`${name}` is a [prompt parameter](running.md#fill-prompt-parameters).
Malformed placeholders fail configuration loading even in unused templates.
See [applying templates](running.md#apply-a-template) for input composition and limits.

A template is a prompt for any agent or profile, chosen per run with `-t`. To keep a prompt together with an agent and its settings, or to give a workflow step a
prompt, [give a profile its own prompt](#give-a-profile-its-own-prompt) instead.

## Give a profile its own prompt

A profile can carry a `prompt` that uses the template syntax. A profile with a `prompt` is a saved
task that runs by name, and it is the way to give a [workflow step](workflows.md) a prompt:

```toml
[profiles.remove-empty]
agent = "claude"
prompt = "Delete empty files under $folder."
```

`prat remove-empty src` fills `$folder`; see
[prompt parameters](running.md#fill-prompt-parameters). `-t NAME` replaces the profile's prompt for
one run. The prompt is validated like a template, even for unused profiles.

- A profile inherits `prompt` through `extends`; the nearest ancestor that sets one wins. A child
  can replace it but cannot clear it.
- A child that `extends` a profile and sets a different `agent` reuses that prompt, so one prompt
  runs on several agents without copying it:

  ```toml
  [profiles.review]
  agent = "claude"
  prompt = "Review this change:\n\n$input"

  [profiles.review-cx]
  extends = "review"
  agent = "codex"
  ```
- `[defaults]` does not accept `prompt`.
- `prat list profiles` shows the prompt and its parameters, and `prat help NAME` the full
  prompt.

## Choose a config file

| Scope | Path |
| --- | --- |
| Global | `$XDG_CONFIG_HOME/pratfall/config.toml`, or `~/.config/pratfall/config.toml` when `XDG_CONFIG_HOME` is absent, empty or relative. |
| Local | The nearest `.pratfile` in the directory where you invoke Prat or one of its parents. |
| Explicit local | `--config PATH`, which replaces automatic `.pratfile` discovery. |

Prat searches the invocation directory, then each parent up to the filesystem root, and uses the
first `.pratfile` it finds; it never merges several local files. It merges that file over the
global config. `--cwd` does not affect config discovery. Relative `--config` paths resolve from
the invocation directory.

Missing global and automatic local files are allowed. A missing file explicitly selected with
`--config` is an error. Every existing file requires `version = 1` and must be a regular file of
at most 4 MiB.

### Trust a `.pratfile`

A `.pratfile` can set agent commands, command prefixes and native arguments, so cloning a
repository and running `prat` in it would otherwise execute whatever that repository chose. Prat
therefore loads an automatically discovered `.pratfile` only when its directory, or a directory
above it, is trusted. Review the file, then trust its directory:

```sh
prat trust            # the invocation directory
prat trust ~/src/team-repo
```

Trust covers the directory and everything under it, so trusting a repository root also covers
running Prat from its subdirectories, and trusting `~/src` covers every repository below it,
including the `.pratfile` of any repository cloned there later. Edits
to a trusted `.pratfile`, such as a teammate's change arriving with `git pull`, keep it trusted.
Prat records the directory's resolved real path in `$XDG_STATE_HOME/pratfall/trusted.json` (default
`~/.local/state/pratfall/trusted.json`, also used when `XDG_STATE_HOME` is relative).

An untrusted `.pratfile` fails every command, naming the file and the directory to trust:

```text
prat: /src/team-repo/.pratfile: local config is not trusted; review it, then trust its directory and everything under it with: prat trust /src/team-repo
```

A `.pratfile` belongs in a project folder. One in your home directory, or in a folder above it,
applies to every folder under it, and trusting that folder would trust every repository you clone
there. For such a file the message points to the global config instead of `prat trust`:

```text
prat: /home/me/.pratfile: local config is not trusted; a .pratfile in your home directory applies to every folder under it; use the global config instead: /home/me/.config/pratfall/config.toml
```

Like git's `safe.directory`, Prat also checks who owns the file and who can write its folder:

- A `.pratfile` owned by another user (not you and not root) is never loaded, even in a trusted
  directory. It fails like an untrusted one, names the owner, and points to `--config`.
- `prat trust DIR` refuses a directory owned by another user, or one that other users can write
  to, such as a shared `/tmp`; anyone could put a `.pratfile` there later.
- For an untrusted `.pratfile` in such a directory, the message and `config path` suggest
  `--config PATH` instead of `prat trust`:

```text
prat: /tmp/.pratfile: local config is not trusted, and its directory can be written by other users; review it, then pass it with --config /tmp/.pratfile
```

Shell completion skips an untrusted `.pratfile` and still offers names from the global config.

List and revoke trusted directories with:

```sh
prat trust --list
prat trust --revoke ~/src/old-clone
```

`--list` prints one trusted directory per line, sorted, and marks a directory that no longer exists
with ` (missing)`; with an empty store it prints nothing. `--revoke [DIR]` removes the entry for DIR
(default: the invocation directory), resolved like `prat trust DIR`. DIR need not exist, so a
`(missing)` entry can be removed by the path `--list` printed. Revoking a directory that was never
trusted reports `DIR was not trusted` and succeeds. A directory that is trusted only through a
trusted parent cannot be revoked on its own: Prat exits 2, names the parent and leaves the store
unchanged. `--list`, `--revoke` and a bare `DIR` cannot be combined.

With `--json`, `prat trust` prints the directory's `path` and `"trusted": true`, `--revoke` prints
`path` and `"trusted": false`, and `--list` prints `directories`, an array of `path` and
`exists` records.

The global config and a file passed with `--config PATH` are trusted because you selected them,
so `prat trust` rejects `--config` with exit 2; trust a directory with `prat trust DIR` instead.

Create a local file in the current directory with:

```sh
prat config init --local
```

`config init` creates the commented starter with mode `0600` and fails if the file already exists.
`--local` writes `./.pratfile` instead of the global file. It refuses, exit 2, when a `.pratfile` in
a folder above already applies here (`--local: PATH already applies here; edit it, or run from its
folder`; for a `.pratfile` in your home directory or above it, the message gives the same advice
as an ordinary run: `a .pratfile in your home directory applies to every folder under it; use the
global config instead: PATH`), or when the current folder is your home directory or contains it
(`--local: DIR: a .pratfile in your home directory …; use the global config instead: PATH (prat
config init)`), and cannot be combined with `--config`. Unless the folder is already trusted, it prints the
`prat trust DIR` command to run once you have reviewed the file; it never trusts the folder itself.
Ordinary runs never write configuration.

## Merge global and local settings

Settings resolve from highest to lowest priority:

**Invocation flags → selected profile → its `extends` chain → local defaults → global defaults.**

| Setting | Merge rule |
| --- | --- |
| `[defaults]` | Merge field by field; local values win, with the instruction pair grouped below. |
| `[profiles.NAME]` | A local profile replaces the entire global profile with that name. |
| `[templates.NAME]` | A local template replaces the entire global template with that name. |
| `[agents.NAME].command` | A local command array replaces the global array for that agent. |
| `[agents.NAME].command_prefix` | A local prefix replaces the global prefix for that agent, independently of `command`. |
| `schema` | The higher-priority source path replaces the lower-priority path. |
| `instructions`, `instructions_file` | One override group: either higher-priority form clears the lower-priority form. |
| `native_args`, `add_dirs`, `attachments`, `command_prefix` | The higher-priority array replaces the lower-priority array, even when empty. Arguments after `--` are the exception: they are appended to the resolved `native_args`. |

Profiles from every file remain available. A profile inherits only through an explicit
`extends`; omitted fields then fall back to the merged defaults.

For example, this `.pratfile` replaces the global `simple` profile above. It changes the model and
drops `effort = "low"`:

```toml
version = 1

[profiles.simple]
agent = "codex"
model = "project-model"
```

Replace `project-model` with a model supported by your agent. Other global profiles remain
available.

A run that uses a replaced profile warns once on stderr, naming the profile and both files: the
selected profile or any profile in its `extends` chain, the `-t` template, or a workflow and the
profiles its steps use (once, from the workflow, not per step). Runs of other selectors, `list`,
`help`, `doctor`, `trust` and `config path`/`init` stay quiet; `config validate` prints every
replacement as a `note:` line and still exits 0, and its `--json` lists them in `notes`. The
warning also applies to `--json` runs. With `--progress`, a slow stderr reader can cause warnings
to be dropped.

Templates follow the same replacement and warning rules, naming the template and both source
files. Definitions in both files are validated before replacement, so an invalid global template
cannot be hidden by a local override.

## Extend a profile

`extends` names a parent profile. The child inherits its fields and overrides what it sets:

```toml
# the global config: bases shared across projects
[profiles.claude-base]
agent          = "claude"
model          = "claude-sonnet-5"
max_budget_usd = 2.0
timeout        = 1800

[profiles.codex-base]
agent  = "codex"
effort = "medium"
```

```toml
# a project's .pratfile
[profiles.weekly]
extends = "claude-base"
model   = "claude-opus-5"
```

`weekly` runs Claude Code with `claude-opus-5`, the base's budget, and a 1800 second timeout.

This is how backend-specific settings are shared. `[defaults]` cannot do it: defaults reach
every profile and agent, so a `max_budget_usd` default fails every run of a Codex profile. A base
profile reaches only the children that ask for it.

Rules:

- `extends` takes one profile name. Chains are allowed (`weekly` → `claude-slow` → `claude-base`)
  and give composition without a precedence rule to memorise: the nearest ancestor wins.
- The parent is looked up in the merged namespace of both loaded files, so a `.pratfile` child
  can extend a base defined in the global config.
- A profile with `extends` may omit `agent` and takes its nearest ancestor's. A profile without
  `extends` must declare one. A child may override `agent`; an inherited option the new agent
  does not support is then rejected, naming the parent field that supplied it.
- Arrays replace rather than merge, exactly as they do between files. A child setting
  `native_args = ["--strict-mcp-config"]` gets only that flag, not its parent's native arguments.
- Inherited values beat `[defaults]`, including the defaults of a nearer file: the chain is part
  of the profile, and profiles outrank defaults.

Errors name the file and the field:

```
.pratfile: profiles.weekly.extends: unknown profile 'claude-basee'.
.pratfile: profiles.b.extends: inheritance cycle: a -> b -> a.
```

A profile cannot extend itself, and naming an agent (`extends = "claude"`) reports an unknown
profile because agent names cannot be profile names — inherit the agent from a base instead.

## Configure commands and wrappers

Use `[agents.NAME].command` to set an executable and any fixed arguments:

```toml
[agents.codex]
command = ["codex"]
```

Bare executable names use `PATH`. Relative executable paths containing `/` resolve from the config
file's directory. Arguments are literal strings: Prat performs no shell, variable, or tilde
expansion.

To use a shell function, expose it through a trusted executable wrapper and configure that command.
See [configuration examples](../../examples/README.md).

Use `command_prefix` to run every agent through the same launcher, such as a secrets injector,
instead of repeating it in each agent's `command`:

```toml
[defaults]
command_prefix = ["sops-exec"]

[agents.droid]
command_prefix = []
```

Prat prepends the prefix to the agent's resolved command, whether built in or set through
`[agents.NAME].command`, so `prat cx` above runs `sops-exec codex`. The prefix resolves in this
order: selected profile and its `extends` chain, then `[agents.NAME].command_prefix`, then local
and global `[defaults]`. An empty array removes an inherited prefix, as for `droid` above. There is
no command-line flag. The prefix follows the same path rules as `command`: a relative first
element containing `/` resolves from the defining config file's directory, and later elements are
literal. `--dry-run` shows the prefixed argv, and `prat doctor --versions` probes through the
prefix while availability still checks the agent's own executable.

If the selected local path is a symlink to the global file, Prat loads it once and reports only the
selected path. Relative commands still resolve from that path's directory.

## Set environment variables

`env` sets environment variables for the agent process, in a profile or `[defaults]`:

```toml
[profiles.review]
agent = "claude"
env = { CLAUDE_CODE_MAX_OUTPUT_TOKENS = "16000", MY_TOKEN = "${REVIEW_TOKEN}", DEBUG = "" }
```

Names use letters, digits and underscores and do not start with a digit. Each value is a string;
`""` sets the variable to an empty value. `${NAME}` expands from prat's own environment when the
profile runs, with no shell, so other `$` text stays literal. A `${NAME}` that is unset fails that
run, exit 2, naming the file and key. Keys merge by name: the profile and its `extends` chain
override `[defaults]`, and local values override global ones, one name at a time. There is no
command-line flag.

The agent inherits prat's environment with these values added. `--dry-run` lists the names
(`env: CLAUDE_CODE_MAX_OUTPUT_TOKENS, MY_TOKEN, DEBUG`) and never the values; `prat help NAME`,
`prat list profiles` and their JSON show names only. A name that prat itself sets for the agent,
such as Kilo's `KILO_NO_DAEMON` or the Claude variables that `provider` sets, fails the run.

`OPENROUTER_API_KEY` is not one of those: `provider = "openrouter"` reads it from the agent's
environment, so one key per profile works, for example
`env = { OPENROUTER_API_KEY = "${OR_WORK}" }` on a work profile and `"${OR_PERSONAL}"` on another.

## Inspect and validate

```sh
prat list
prat list profiles
prat help weekly
prat config validate
prat --config custom.toml list
prat --config custom.toml config validate
```

`prat list` prints profiles, workflows, templates and agents as aligned tables, one row each; `prat
list SECTION` prints one of them, and `--json` returns every field. A profile row shows NAME,
AGENT, EXTENDS, SETS (what the profile itself sets) and FROM: `global` for the global config file,
`local` for the `.pratfile` or a `--config` file, or `local, replaces global` when a local profile
replaces a global one of the same name. A profile
that cannot be resolved, such as one whose `extends` names no profile, stays listed with AGENT `-`
and FROM `… (broken; prat config validate)`. SETS shows short values in full and text or list settings, such as
`prompt`, `instructions` and `native_args`, by key only, with a prompt's parameters in
brackets: `prompt (topic)`. On a terminal a long SETS cell is cut with `…` to fit the width, never
below 20 columns; piped output is never cut.

`prat help NAME` shows a profile's resolved settings with the origin of each value:

```text
weekly: profile for claude, global (/home/u/.config/pratfall/config.toml)
extends: base
parameters: topic

SETTING     VALUE          ORIGIN
model       claude-opus-5  profiles.base
effort      high           profiles.weekly
timeout     3600           built-in default
max_prompt  4 MiB          built-in default
prompt      (below)        profiles.weekly

prompt:
  Summarise ${topic}
```

ORIGIN names the profile layer or `defaults` table that set the value, with ` (local)` when it came
from the `.pratfile` or `--config` file; `agents.NAME` for a `command_prefix` from `[agents.NAME]`; or `built-in
default`. `prompt` and `instructions`, and any other value that would make a row wider than 100
columns, read `(below)` in VALUE and follow the table under their own heading, indented and in
full.

`config path` prints one line per config file in effect, global first, with a note when a file is
not loaded:

```text
global  /home/u/.config/pratfall/config.toml
local   /home/u/repo/.pratfile (untrusted, not loaded; prat trust /home/u/repo)
```

The global line reads `(not created; prat config init)` when that file does not exist, and a
`--config PATH` file shows as `local   PATH (--config)` beside the global line, since it merges
over it. An untrusted `.pratfile` in your home directory or above it reads `(untrusted, not
loaded; a .pratfile in your home directory applies to every folder under it; use the global config
instead: PATH)` instead, and one that is owned by another user
or sits in a folder other users can write reads `(untrusted, not loaded; it is owned by NAME; pass
it with --config)` or `(untrusted, not loaded; its directory can be written by other users; pass it
with --config)`. There is no `local` line when no
`.pratfile` is found. `--json` returns `files`, one
`{"scope", "path", "exists", "loaded", "trusted"}` record per line, with `trusted` null for the
global and `--config` files. `config init` targets the global file unless `--local` or
`--config PATH` is supplied. `config validate` checks the merged configuration and lists the loaded files.

Every command checks each loaded file for TOML syntax, unknown keys, field types, names and
`version` before merging, and fails on the first error. A problem that belongs to one profile or
workflow is reported only when that profile or workflow is used: a setting its agent does not
support (including one from `[defaults]` or a parent), an `extends` that names no profile or forms
a cycle, a native argument prat reserves, or an invalid workflow step. A run of it, or `prat help
NAME`, fails with that problem and exit 2; a workflow fails before any step starts
when a step names a broken profile. Other profiles and `prat list` keep working, `prat doctor`
reports the problem and exits 2, and a profile that extends a broken parent fails like the parent.

`config validate` is the full check. It checks every profile and workflow, prints one line per
problem (name collisions first, then profiles and workflows in file order) and exits 2 if there
are any. When a file fails to load, the problem is listed first, and the profiles and workflows of
the files that did load are still checked. Errors name the source file and field, including
inherited settings. OpenCode profiles
are checked against OpenCode 1 rules, since the installed version is known only when a run probes
it; a profile that OpenCode 2 would refuse, such as `effort` without a `model`, gets a note naming
the reason, in `config validate` and `prat doctor`.

With `--json`, `config validate` prints the same object whether it passes or fails: `valid`, the
`files` records `config path --json` prints, `problems` and `notes`. See
[management commands](json.md#previews-and-management-commands).

## Extra directories

Use `add_dirs` in a profile or `[defaults]`:

```toml
[profiles.monorepo]
agent = "codex"
add_dirs = ["../shared", "../other project"]
```

Claude, Codex, Gemini, Qwen and Copilot support extra directories. Each relative path uses the
file defining that value as its base, including inherited global defaults. `~` expands to the
user's home. Paths preserve directory-symlink traversal through `..`; no shell or variable
expansion occurs. A higher-priority list replaces the entire inherited list. `add_dirs = []`
clears inherited directories and is neutral even for an agent without directory support.

Defaults apply to every profile. An unsupported profile must clear `add_dirs` explicitly or it
fails when it runs. The inventory
shows resolved paths. Configuration listing and validation do not check directory existence;
only the selected run checks directories, before reading the prompt or opening an editor.
Gemini and Qwen reject paths containing commas or ending in whitespace because their native
parsers split commas and trim values. A nonempty public list conflicts with the corresponding
native directory flags in `native_args`; empty lists leave native flags usable.

Selected directory paths are canonicalized through the filesystem before native argv is built.
This preserves symlink/`..` targets even when a native parser would otherwise collapse `..`
lexically. Config inspection retains the joined source spelling and does not inspect targets.

The Gemini/Qwen delimiter restrictions apply to both configured spellings and selected canonical
targets. Configuration validation rejects an unrepresentable spelling without inspecting its target.

## Appended instructions

```toml
[profiles.review]
agent = "claude"
instructions_file = "rules/review.md"
```

Use either `instructions = "Cite file paths"` or `instructions_file = "rules.md"` in any profile
or `[defaults]`, for Claude, Codex, Qwen or Droid. Both fields in the same table are an error.
They are one override group across CLI, profile, local defaults and global defaults: a higher
layer's text replaces an inherited file, and a higher layer's file replaces inherited text.
Only the winning field retains source provenance. Blank text is invalid, not a clearing value.

A file path is based on its defining config's directory even when inherited. Configuration
listing and validation check types, inline text, capabilities and native conflicts without
opening instruction files. Only a selected run reads its winning file, before prompt acquisition.
Backend-specific defaults affect every profile: an unsupported profile fails when it runs.
Put instructions on supported profiles when sharing a config across other backends.

Codex replaces its native configured `developer_instructions` value for the invocation, while
retaining its built-in guidance. See [content bounds and native mappings](running.md#append-instructions).

## Upgrade existing profiles

Built-in agent names, aliases and management commands win over profile and workflow names. When an
upgrade adds a built-in named like one of your profiles or workflows, Prat drops only that entry,
with one warning per invocation, and everything else keeps working. Using the name fails with the
same text rather than running the built-in agent with your prompt: `prat NAME`, `prat help NAME`, a
workflow step whose `profile` is NAME, and a profile that `extends` it. A management command of that
name runs as usual. `prat config validate` reports every collision and exits 2. Rename the entry
and update commands that use it.

### Upgrading to 1.5.0

An agent that dies from a signal while Prat was not interrupted, such as one the kernel kills for
running out of memory, now reports `status: "error"` instead of `"interrupted"`; the error code
stays `native_signal` and the exit code stays `128 + signal`. `interrupted` now always means Prat
itself was stopped, and such a run now sends the completion notification as a failure. Every run
result, and the result of every workflow step that ran, gains `native_signal`, the signal's name
(`"SIGKILL"`) or null, and `native_exit_code` is null instead of a negative number when a signal
ended the agent, including one Prat stopped on a timeout or interruption. The message reads
`Claude Code died from SIGKILL (signal 9)`. Scripts that read a negative `native_exit_code` or
`interrupted` as an agent crash should read `native_signal`, or `error.code` `native_signal`.

`prat doctor` now checks the config as `prat config validate` does and reports the problems it
finds instead of refusing to run. It prints a `Config` section, an `Agents` section and a last line
`no problems found`, `1 problem found` or `N problems found`, and exits 2 for a config problem and 127 when no
agent is installed, where it used to exit 0. A script that runs `prat doctor && …` now stops on a
broken setup. Its JSON renames each agent's `available` to `installed`, adds `files`, `problems`
and `notes` in the `config validate --json` shape, and adds `status`, `exit_code` and `error` when
there is a problem. Read `.agents[].installed` instead of `.agents[].available`.

A `.pratfile` owned by another user is no longer loaded, even in a trusted directory, and `prat
trust` now refuses a directory that another user owns or that other users can write to. On a
shared machine, a run that relied on such a file now fails with the owner's name; review the file
and pass it with `--config PATH`, or copy it to a folder you own. A directory trusted before this
release stays in the trust store.

### Upgrading to 1.4.0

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
bytes; the limit is 4 MiB (built-in default); raise max_prompt to send more`. Set
`max_prompt = "8m"` in `[defaults]` or a profile to keep the old limit. `prat help AGENT` shows `max_prompt` in a settings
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

### Upgrading to 1.3.0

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

### Upgrading to 1.2.0

`prat trust` is now a management command, so `trust` is a reserved name: rename a
`[profiles.trust]` or `[workflows.trust]`, for example to `[profiles.my-trust]`.

`.pratfile` discovery now searches parent directories. In a subdirectory below an untrusted
`.pratfile`, Prat used to run with the global config only; it now refuses until you review that
file and run `prat trust` on its directory. A `.pratfile` in a parent directory also now applies to
every subdirectory that has none of its own.

In `--dry-run --json` previews, `schema_transport` is now the token `inline` or `file`, replacing
`inline JSON` and `temporary prepared file`. Update scripts that compare it; the text preview keeps
the readable wording.

A native exit status of 2, 124, 126, 127 or 128 and above now makes Prat exit 1, so those codes
keep only their [Prat meaning](json.md#errors-and-partial-results). Other native statuses still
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

### Upgrading to 1.1.0

`completion` is also reserved, for the shell completion command. Rename an existing
`[profiles.completion]` and update invocations that select it before upgrading.

### Upgrading to 0.9.1

`templates` is also reserved. Rename an existing `[profiles.templates]` and update invocations
that select it before upgrading.

### Upgrading to 0.9.0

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

## Tool availability

Tool names differ on every agent, so tool limits are the agent's own flags in `native_args`:

```toml
[profiles.read]
agent = "claude"
native_args = ["--tools=Read,Grep", "--disallowedTools=mcp__*"]

[profiles.droid-read]
agent = "droid"
native_args = ["--only-tools=Read,Grep,LS"]
```

Arguments after `--` are appended to these, so a run cannot drop the profile's limits. See
[native tool flags](running.md#limit-tools-with-native-arguments) for each agent's flags and
caveats.

## Configure native agent selection

Native agent names belong to each agent, so a profile selects one with the agent's own flag:

```toml
[profiles.review]
agent = "claude"
native_args = ["--agent=reviewer"]
```

`agent` chooses the Prat backend, `review` names the Prat profile, and `--agent=reviewer` selects an
existing Claude Code agent. To run another persona, select another profile. See
[native agent selection](running.md#select-a-native-agent).

## Attachments

```toml
[profiles.visual]
agent = "codex"
attachments = ["images/screenshot.png", "images/detail.png"]
```

`attachments` is an ordered array of nonempty path strings. Paths resolve relative to the defining
configuration file, independently for global defaults, local defaults and profiles. CLI
`--attachment` paths use the invocation directory, even with `--cwd`. A higher-priority array replaces the whole
inherited list; `attachments = []` clears it and is neutral on every backend. Defaults affect every
profile, so unsupported profiles must clear backend-specific attachments or they fail when run.
Hermes accepts at most one attachment.

Loading, listing and validating configuration do not open attachment files. Only the selected
invocation validates its winning files before prompt acquisition; missing files in unused profiles
or overridden arrays are not read. Selected paths become canonical filesystem targets to preserve
symlink/`..` traversal. Each must be regular and readable. Prat checks a single byte without text
conversion and passes the path to the native agent. Files can change after validation; there is no
snapshot. Native image/document formats, model support and size limits remain native-authoritative.
See [running with attachments](running.md#native-attachments) for restrictions and task input.

## Configure schema output

```toml
[profiles.structured]
agent = "claude"
schema = "schemas/answer.json"
```

Schemas are supported for Claude, Codex and Qwen (v0.24.0+).
`schema` is a nonempty path string relative to its defining config file. CLI `--schema PATH`
overrides it relative to the invocation directory. Prat preserves symlink/`..` traversal and reads
only the winning selected file, before prompt acquisition. `prat help NAME` shows source paths;
`prat config validate` checks structure and capabilities without opening schema files.
Schema defaults inherited by an unsupported profile fail that profile when it runs. Use
agent-specific profiles for backend-specific defaults.
See [schema output](running.md#request-schema-output) for input limits and native validation.


## Pi profiles

A Pi profile can select its model, thinking level, tool filters and attachments:

```toml
[profiles.pi_review]
agent = "pi"
model = "anthropic/claude-sonnet-4-5"
effort = "high"
attachments = ["notes/context.txt"]
native_args = ["--tools", "read,grep,find,ls", "--exclude-tools", "bash"]
```

Use a model available in your native Pi configuration. All normal option precedence and
config-relative attachment path rules apply. See [Pi behavior](agents.md#pi).

## Notifications

`notify`, `notify_method`, and `notify_after` follow the same precedence as other options:
CLI → profile → local defaults → global defaults. Only `notify` has CLI flags
(`--notify` / `--no-notify`); the other two are set in config only. See
[get a completion notification](running.md#get-a-completion-notification) for the gate
conditions, the `notify_method` values, and what each terminal emulator receives.
