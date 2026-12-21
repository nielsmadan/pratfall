# Agents and limitations

Use an agent name or alias to choose which CLI runs your prompt:

```sh
prat claude "fix this bug"
prat cc "fix this bug"
```

Both commands run Claude Code. Run `prat list agents` to list available names and aliases, and `prat AGENT --help` for the
settings an agent supports. Where model selection is supported, Pratfall passes model identifiers to the native CLI;
it does not maintain a fixed model catalog.

- [Selectors](#selectors)
- [Shared controls and limitations](#shared-controls-and-limitations)
- [Native behavior](#native-behavior)

## Selectors

| Agent | Name | Aliases | Output, usage and limits |
| --- | --- | --- | --- |
| Claude Code | `claude` | `cc` | Structured result, token usage, modelUsage IDs, native USD cost; invocation-only fast override |
| Codex | `codex` | `cx` | Structured event stream and token usage; invocation-only fast override |
| Gemini | `gemini` | `gm` | Structured result, token usage, and stats model IDs; no native cost or effort override |
| Antigravity | `antigravity` | `ag`, `agy` | Structured stream and cumulative usage; stdin mode requires 1.1.15+ |
| Copilot | `copilot` | `cp` | Structured final text and root-message model IDs; no token counts or USD cost |
| Kiro | `kiro` | none | Text mode; usage unknown |
| Cursor | `cursor` | `cu` | Validated JSON result envelope; usage unknown; no effort override |
| OpenClaw | `openclaw` | `claw` | Embedded `agent exec`; optional token usage, model identity, and native USD cost |
| Hermes | `hermes` | `hm` | Quiet text mode; usage unknown |
| OpenCode | `opencode` | `oc` | Structured stream, token usage, and per-step native USD cost (usually unknown on 2.x); model IDs unavailable |
| Warp | `warp` | none | Legacy executable `oz`; NDJSON agent text; model override, no effort or accounting |
| Qwen Code | `qwen` | none | JSONL final result, token counts and root-message model IDs; model and native session-turn limit |
| Amp | `amp` | none | JSONL final result and optional token counts; invocation-only fast override; no generic model, effort or budget override |
| Reasonix | `reasonix` | `rx` | Whole JSON final result and native token counts; configured provider selector and provider-specific effort |
| Droid | `droid` | `dr` | Whole JSON result; model and provider-specific reasoning effort; accounting unknown |
| Kimi Code | `kimi` | none | Latest assistant text and returned session ID; native autoapproval; model override; accounting unknown |
| Mistral Vibe | `vibe` | none | Whole public-history JSON; native turns/USD limits; no model/effort override or accounting |
| Crush | `crush` | `cr` | Quiet text capture; local run autoapproval; model and effort override; accounting unknown |
| Devin | `devin` | `dv` | Print text capture; requires trusted workspace; model override; accounting unknown |
| Cortex Code / CoCo | `cortex` | `co` | Exec text capture; Snowflake connection required; model/effort/turns; accounting unknown |
| Grok Build | `grok` | none | Whole JSON result; model/effort/turns; native tokens, model IDs and complete USD cost |
| Goose | `goose` | none | Last assistant text from JSON history; native USD cost and turn limit; token usage unknown |
| Kilo | `kilo` | none | OpenCode-compatible events, token usage and native USD cost; daemon attachment disabled |
| Pi | `pi` | none | v0.85.1+ JSON events; model/effort/attachments; native session saving |

## Shared controls and limitations

### Text output

Kiro's text mode can include banners or progress on stdout. Hermes is also text-only in the
selected quiet one-shot path.

### Schema output

`--schema PATH` / `schema` is supported by these agents:

| Agent | Native transport | Authoritative answer |
| --- | --- | --- |
| Claude | `--json-schema JSON` | Terminal `structured_output`. |
| Codex | `--output-schema FILE` | Last completed `agent_message`, with `turn.completed`. |
| Qwen 0.24+ | `--json-schema @FILE` | Terminal success `structured_result`. |

Pratfall emits compact JSON as `output` and the parsed value as `structured_output`. Native dialect
validation remains authoritative; Qwen roots must accept objects. No implicit version probe runs.
See [schema output rules](running.md#request-schema-output) and the verified contracts for
[Claude](../reference/claude.md#schema-output-verified-2026-09-18),
[Codex](../reference/codex.md#schema-output-verified-2026-09-18) and
[Qwen](../reference/qwen.md#schema-output-verified-2026-09-18).

### Budgets

There is no verified hard token cap shared by all agents. Claude and Vibe expose native USD and
turn budgets. Copilot's soft per-response AI-credit limit is a native argument:
`prat copilot "…" -- --max-ai-credits=50`. Hermes, Qwen, Cortex, Grok and Goose support native turn counts. Pratfall forwards these controls with their
native guarantees.

### Fast mode

Claude fast mode is passed as an inline `fastMode` setting for the current invocation. Codex fast
mode is passed as `service_tier="priority"`; false selects `service_tier="default"`. Amp fast mode
is passed as `--fast`; false adds nothing, because Amp's execute mode starts in Standard mode on
every run. Pratfall does
not edit native settings, choose a different model, or infer account eligibility or pricing.

### Providers

`provider = "openrouter"` (or `--provider openrouter`) runs the agent's own harness on an
OpenRouter model. `--model` is then an OpenRouter model id such as `openai/gpt-6.2-sol` on every
supporting agent; Pratfall adds the `openrouter/` prefix where the agent expects it and never
doubles it. OpenCode, Kilo, Pi and OpenClaw select the provider only through the model, so a run
there without a model fails before launch.

| Agent | Native mapping |
| --- | --- |
| Claude Code | Environment `ANTHROPIC_BASE_URL=https://openrouter.ai/api`, `ANTHROPIC_AUTH_TOKEN` from `OPENROUTER_API_KEY`, and an empty `ANTHROPIC_API_KEY`. |
| Codex | `-c model_provider="openrouter"` and `model_providers.openrouter` keys `name`, `base_url="https://openrouter.ai/api/v1"`, `env_key="OPENROUTER_API_KEY"` and `wire_api="responses"`, for this run only. |
| OpenCode, Kilo, Pi, OpenClaw | `--model openrouter/MODEL`. |
| Goose, Hermes | `--provider openrouter`. |

Claude Code and Codex need `OPENROUTER_API_KEY` in Pratfall's environment or the profile's `env`:
unset or empty fails before launch, exit 2, naming the variable, with no fallback to your
subscription. To bill profiles to different keys, set it per profile from another variable:

```toml
[profiles.cx-work]
agent = "codex"
provider = "openrouter"
model = "openai/gpt-6.2-sol"
env = { OPENROUTER_API_KEY = "${OR_WORK}" }
```

The other agents read
their own OpenRouter credentials. The key never appears in `--dry-run` output, JSON or errors; a
preview lists the Claude variables by name. A Claude Code run through OpenRouter reports
`cost_usd` as null, since its native figure assumes Anthropic pricing. While `provider` is set,
Goose, Hermes and Pi refuse a native `--provider`, Codex refuses native `-c model_provider` and
`model_providers.*` keys, and a profile `env` entry for a variable Pratfall sets fails the run.
OpenRouter notes that Claude Code is only guaranteed to work with Anthropic's own models.

### Extra directories

| Agent | Native mapping | Native scope |
| --- | --- | --- |
| Claude Code | `--add-dir PATH` | Additional directories for file access. |
| Codex | `--add-dir PATH` | Additional writable roots alongside the workspace. |
| Gemini | `--include-directories PATH` | Additional workspace directories. |
| Qwen Code | `--include-directories PATH` | Additional workspace directories. |
| Copilot | `--add-dir=PATH` | Additional entries in the allowed-paths list. |

`--add-dir` / `add_dirs` is unsupported for other agents unless the configured list is empty.
These settings retain each agent's native permissions and tool approvals; Pratfall adds no automatic
approval flags. Gemini and Qwen split commas and trim each value, so Pratfall rejects directory
names that would change during parsing. Directory availability does not prepend files to the prompt;
use `--context` for that behavior.

### Appended instructions

| Agent | Native mapping |
| --- | --- |
| Claude Code | `--append-system-prompt=TEXT` |
| Codex | `-c developer_instructions=TOML_STRING` |
| Qwen Code | `--append-system-prompt=TEXT` |
| Droid | `--append-system-prompt=TEXT` |

Other agents reject both `instructions` and `instructions_file`. Built-in guidance remains in
place; Codex's value replaces an existing native configured `developer_instructions` value.
Pratfall reads file content itself and forwards validated text through the same mapping. Native
argument-size limits still apply. See [instruction inputs](running.md#append-instructions).

### Tool limits

Claude, Qwen, Copilot, Droid, Vibe and Pi limit tools through their own
[native flags](running.md#limit-tools-with-native-arguments). These are native tool filters, not
an OS sandbox or a permission approval mechanism.

### Agents that take the prompt as an argument

These agents receive the prompt, context files and templates included, as one command argument
instead of on stdin. Their prompt limit is the smaller of `max_prompt` and the limit on that
argument: 1 MiB (1,048,576 bytes) on macOS, or on Linux, which limits one argument to 128 KiB
counting its terminating NUL, 131,071 bytes less the flag that shares the prompt's argument.

| Agent | Prompt argument | Limit on Linux |
| --- | --- | --- |
| Gemini | `--prompt=PROMPT` | 131,062 bytes |
| Copilot | `--prompt=PROMPT` | 131,062 bytes |
| Kiro | `-- PROMPT` | 131,071 bytes |
| Cursor | `-- PROMPT` | 131,071 bytes |
| Kimi Code | `--prompt=PROMPT` | 131,062 bytes |
| Warp | `--prompt=PROMPT` | 131,062 bytes |
| Devin | `-- PROMPT` | 131,071 bytes |
| Grok Build | `--single=PROMPT` | 131,062 bytes |

`prat list agents --json` and `prat help AGENT` report the limit as `argument_prompt_limit`. See
[supply a prompt](running.md#supply-a-prompt) for the messages an oversized prompt or command line
gives.

### Antigravity timeouts

Pratfall's own `--timeout` bounds an Antigravity run; native `--print-timeout` applies to print mode
only and is reserved.

## Native behavior

Agents without a section below are described in their [reference page](../reference/overview.md).

Native flags after `--` pass unless Pratfall controls them; see
[Pass native arguments](running.md#pass-native-arguments). Native flags you pass may change the
agent's saved settings, as when you type them yourself. The flags listed per agent below are
the ones Pratfall knows, with their value counts, so they also accept a value as the next word. Any
other flag passes as one token, with its value joined by `=`.

Every supported agent's parser accepts `--flag=value` except Pi's, whose
built-in flags take their value only as the next word; Pratfall splits `--flag=value` into two words
for the Pi flags it knows, and Pi hands any other `--flag=value` to its extensions. Short flags differ:
Gemini, Qwen, Kilo, Cortex and OpenCode read `-xVALUE` as a group of short flags, so use the long
form or `-x=VALUE` there. Antigravity's Go parser treats `-name` and `--name` as the same flag.
`--help`, `-h` and `--version` are reserved for every agent, since they replace the run's output.

### Pi

Requires Pi v0.85.1 or newer. `prat pi "review this checkout"` uses `pi --print --mode json`
with stdin. Pi trims prompt-edge whitespace and saves its native session by default; use
`prat pi "review" -- --no-session` for an ephemeral native session.

Use `--model provider/model`, `--effort high` or `--attachment screenshot.png`. Effort accepts
`off`, `minimal`, `low`, `medium`, `high`, `xhigh`, and `max`; actual support depends on the native
model. Limit tools with Pi's own flags, as in `prat pi "review" -- --tools read,grep
--exclude-tools bash`; they cover built-in, extension and custom tools.

Pratfall returns the latest completed assistant text after Pi settles its native retries and
compaction. Provider failures are detected even when Pi exits zero. Usage and USD cost cover
emitted assistant messages; hidden compaction or extension inference is not included.

Public `--instructions` is unsupported: Pi interprets values matching existing files as filenames.
Use native `--append-system-prompt` after `--` when those semantics are intended. Public schemas,
extra directories, fast mode and budgets are unsupported. See the
[Pi reference](../reference/pi.md) for supported passthrough flags, path restrictions and evidence.


### Warp

Warp uses local `oz agent run`. Its
[legacy `oz` interface](https://docs.warp.dev/reference/cli/) remains supported; the current docs
promise guidance before support changes. The newer `warp` TUI has no verified one-shot
invocation, so Pratfall does not use it.

- **Permissions:** native permissions and authentication remain active.
- **Native arguments:** `--name`/`-n`, `--strict-mcp-startup` and `--mcp-startup-timeout`.
- **Output:** Pratfall joins NDJSON agent messages in order, excluding reasoning and tool output.
  Tool errors can be recovered from. Exit zero and end of stream complete the run, even without text.

### Qwen Code

Support targets 0.23.3 with plain stdin and stream-json output.

- **Permissions:** Qwen denies unresolved interactive approvals.
- **Controls:** `max_turns` maps to `--max-session-turns` with native counting semantics. No
  generic effort or spend cap is verified. Native flags include `--debug`/`-d`, `--approval-mode`,
  `--system-prompt`, `--append-system-prompt`, `--include-directories` and its `--add-dir` alias.
- **Output:** the final valid result at end of stream determines completion. An intermediate
  subagent error can be followed by root success. Root assistant text and models exclude child
  messages; final usage replaces message snapshots.

### Amp

Amp uses `--execute --stream-json` with plain stdin and one terminal result.

- **Permissions:** Amp defaults to automatic tool approval unless existing native settings enable
  permissions. Pratfall preserves that behavior.
- **Controls:** fast mode maps to `--fast`; model, effort and budget overrides are unsupported.
  Native flags pass unless Pratfall controls them; with `--stream-json-thinking`, thinking stays
  excluded from final output.
- **Output:** native error strings and system errors remain failures. Usage is optional, and
  native mode does not identify a model. The version diagnostic is `amp version`.

### Reasonix

Support targets Reasonix 2.37.0, retaining the older core result envelope. See the
[version-line audit](../reference/reasonix.md).

- **Permissions:** native defaults select automatic mode only for a trusted workspace with
  working write-confining sandbox support; otherwise headless ask mode refuses writes.
- **Controls:** `--model` selects a configured provider name; effort levels depend on the provider.
  Native `--max-steps` counts tool-call rounds and is available after `--`, alongside
  `--permission-mode` and `--show-thinking`. It does not map to `max_turns`.
- **Input and output:** native stdin trims surrounding whitespace. Only a success result completes
  successfully; `recovery_paused` is unfinished even with exit zero. Input, output and cache-read
  counts are preserved. Cache-write counts and USD cost stay unknown because native cache-creation
  and USD aliases have different meanings.

**Shared by Qwen, Amp and Reasonix:** they inherit existing authentication and settings and perform
no setup.

### Droid

Droid uses `exec --output-format json` with plain stdin.

- **Permissions:** read-only by default. You can pass `--auto low|medium|high` after `--`; Pratfall
  never adds it automatically.
- **Controls:** model and reasoning effort are supported. Effort values are
  `none|dynamic|off|minimal|low|medium|high|xhigh|max`; each model accepts its own subset. Custom
  models control reasoning through native provider settings.
- **Output:** Pratfall requires a successful native result object. Usage, observed models and USD
  cost stay unknown.

### Cursor

Cursor saves the model from its `--model` flag as its default for later sessions, so a run that
sets a model through `--model`, a profile or `[defaults]` changes the model a plain `agent` opens
on. Each such run prints `prat: warning: Cursor saves the model from --model as its default for
later sessions` on stderr once, also with `--dry-run` and `--json`; stdout is unchanged. A workflow
prints it, prefixed with `[STEP]`, once for each step that runs Cursor with a model, in a run and in
a preview; in a run each instance of an `each` step warns once under its `[STEP LABEL]` prefix.
Leave the model unset to keep Cursor's saved default. See the
[Cursor reference](../reference/cursor.md).

### Kimi Code

Support targets `@moonshot-ai/kimi-code` 2.1.1+, executable `kimi`; the retired Python `kimi-cli`
is incompatible. Pratfall sends `--output-format stream-json --prompt=TEXT` with empty stdin.
Model selection is supported. Native `--skills-dir` and `--add-dir` accept paths after `--`.
Legacy thinking/print/input-format flags are rejected.

Headless execution automatically approves tools subject to native deny rules. Pratfall returns the
latest nonempty assistant text and the session ID from native resume metadata. Tools, retry
metadata and goal summaries do not become answers. Native exit status and EOF determine success;
usage and cost remain unknown. See the [Kimi Code contract](../reference/kimi.md).

### Goose

`goose run --quiet --no-session --output-format json --instructions -` reads stdin. Configure
provider authentication with `goose configure` first. Public model and turn limits are supported;
select an already-configured provider with native `--provider NAME` after `--`.

Pratfall returns the last assistant text from completed JSON history and native USD cost when
present. Token usage remains unknown. Native permissions remain active. See the
[Goose contract](../reference/goose.md).

### OpenCode

Pratfall supports OpenCode 1.x and 2.x. Each run first calls `opencode --version` through the
configured prefix and builds the matching command; a probe that fails stops the run before launch.
1.x receives `run --format json` with effort as `--variant`. 2.x receives
`run --standalone --format json`, so the session runs in a private server that ends with the
process instead of the shared background service, and effort is appended to the model as
`provider/model#EFFORT`. On 2.x, effort therefore needs a model, and the model must not already
name a `#variant`. 2.x usually omits the final step's token and cost record, so its results often
report `usage` and `cost_usd` as `null`. Authentication and permissions remain native. See the
[OpenCode contract](../reference/opencode.md#opencode-2-verified-2026-10-18).

### Kilo

`kilo run --format json` reads stdin. Pratfall disables automatic daemon attachment through the
child invocation's `KILO_NO_DAEMON=1`, keeping execution in its owned process group. Authentication
and permissions remain native; no approval flag is injected.

Model, effort (`--variant`) and file attachments are supported. Output, token usage and cost use
the shared OpenCode protocol decoder. See the [Kilo contract](../reference/kilo.md).

### Mistral Vibe

Support targets 2.25.2. Bare `--prompt --output json` reads and trims stdin, then returns the
complete public history.

- **Permissions:** native defaults accept edits; headless approval callbacks are denied.
  Remote/teleport execution is blocked because it can synchronize Git and changes the output protocol.
- **Model:** use native settings or a trusted command prefix such as
  `["env", "VIBE_ACTIVE_MODEL=local", "vibe"]` for an already configured model. Generic model and
  effort overrides are unsupported.
- **Limits:** `max_turns` maps to `--max-turns`; `max_budget_usd` maps to `--max-price` in dollars.
  Native usage can exceed these limits before interruption. Native `--max-tokens` counts cumulative
  prompt plus completion tokens. It is available after `--`, alongside `--enabled-tools` and
  `--disabled-tools`.
- **Output:** Pratfall selects the last nonempty assistant message and joins text blocks with blank
  lines, excluding reasoning, tool output and notices. A valid array without assistant text can
  succeed with empty output. Accounting stays unknown.

**Shared by Droid, Kimi and Vibe:** they inherit existing authentication and perform no native
setup or configuration changes.

### Crush

Support targets 0.98.1. `run --quiet` reads stdin and hides the native spinner. Pratfall sends the
original prompt bytes; Crush adds two trailing newlines without trimming the input.

- **Setup and permissions:** existing provider setup is required. Local run automatically
  approves its session.
- **Controls:** model and effort selection are supported; fast and budgets are unsupported.
  Effort maps to `--reasoning-effort`; accepted values depend on the model.
  Optional native flags are `--verbose`/`-v` and `--debug`/`-d`.
- **Server backend:** `CRUSH_CLIENT_SERVER` can select a server whose lifetime is outside Pratfall's
  child process group. Native model overrides there can update workspace preferences.

### Devin

Support uses the 3000.10.21 baseline and documented `-p -- PROMPT` path. The prompt is one literal
argument, so operating-system argument-size limits can apply below Pratfall's input limit.

- **Setup and permissions:** print mode requires existing authentication and an already trusted
  workspace. Pratfall adds no trust bypass; pass native `--respect-workspace-trust=false`, in that
  `=` form, after `--` or in `native_args` to run in an untrusted one. You can pass native
  `--permission-mode VALUE` after `--`; the outcome of every headless tool approval is not
  established.
- **Controls:** model selection is supported; effort, fast and budgets are unsupported.

### Cortex Code

Cortex Code / CoCo uses executable `cortex` and the 1.1.78 baseline. `exec --file -` reads stdin.

- **Setup:** an existing Snowflake account, connection and native authentication/policies are
  required. Pass `--connection`/`-c` after `--` to select an already configured connection.
  Native startup can update its installation and settings; Pratfall performs no setup or
  configuration changes.
- **Permissions:** exec disables plan mode and rejects interactive asks. Cloud controls are
  blocked, including `--github`, which implies cloud execution.
- **Controls:** model selection, effort `minimal|low|medium|high|max` and `max_turns` are supported.
  Turns retain native per-conversation-round counting.

**Shared by Crush, Devin and Cortex:** Pratfall returns bounded, complete stdout with trailing
carriage returns and newlines removed. Banners and progress may appear alongside the answer;
Pratfall cannot detect errors in prose. Native exit status determines success, including empty
output. Usage, reported models and USD cost stay null. Their version diagnostic is `--version`;
normal doctor does not execute it.

### Grok Build

Grok Build uses executable `grok` and the official headless `--single` path. Pratfall selects
whole-document JSON and disables the invocation's auto-update check.

- **Setup and input:** existing xAI API-key or OAuth authentication is required. Pratfall passes the
  prompt as one argument; Grok trims surrounding whitespace.
- **Permissions:** native headless defaults cancel unresolved approvals. Pratfall does not add
  `--always-approve`. Explicit permission, tool, agent, rules, sandbox, approval, structured-output
  and background-wait controls can be passed after `--`.
- **Controls:** model selection, effort `none|minimal|low|medium|high|xhigh|max` and `max_turns` are
  supported. Each model advertises its own effort subset. `max_turns` maps to Grok's native
  agentic-turn limit.
- **Completion:** only `stopReason: end_turn` succeeds. Other terminal reasons return a provider
  error with partial text. Native JSON errors preserve their message on exit zero; a nonzero exit
  reports the native exit status instead.
- **Accounting:** Pratfall maps native fresh input, cache-read, cache-creation, output and reasoning
  tokens, `modelUsage` keys and complete USD cost. Missing cost stays null. Incomplete usage is a
  protocol error rather than exact accounting.

The version diagnostic is `--version`; normal doctor does not execute it.

## Session ids

Requesting a session and reporting one are separate things, and the sets differ.

**Requesting.** Claude Code and Grok support `--session-id ID` / `session_id`, each
mapped to its own native flag. `prat list agents --json` exposes the boolean `session_id` capability;
other agents reject the setting.

Copilot, Droid, Antigravity and Kimi have a native flag that resumes an existing session instead,
and Pratfall runs one fresh session per run, so it does not map them; `amp --thread`,
`cortex`/`crush --session`, `warp --conversation` and native `--session-id` on Qwen and Pi are
reserved. See [requested session ids](../reference/overview.md#requested-session-ids) for the
native wording behind each decision.

**Reporting.** `--json` reports `native_session_id` for these implemented native fields:
Claude Code (`session_id`), Codex (`thread.started.thread_id`), Copilot (`sessionId`),
Cursor and Droid (`session_id`), Kimi Code (`session.resume_hint.session_id`), and Grok
(`sessionId`). `prat list agents --json` declares this
as the boolean `reports_session_id` capability, separately from `session_id`, because the two
sets differ. It prefers what the agent reported and falls back to what was requested, so a run
that dies before reporting still names its session. A reported id that is blank or cannot be
encoded as UTF-8 is dropped rather than emitted, since it would otherwise break the JSON
result. Agents without a session in their protocol report null.

See [naming a session](running.md#name-the-session).

## Native agent selection

Claude Code, Copilot, Vibe and OpenCode take a native agent or persona through their own
`--agent=NAME` after `--` or in `native_args`. This is a native persona within the selected
backend, separate from Pratfall profiles and selectors. Personas can change native permission
behavior; Vibe's `auto-approve` persona can approve tool calls automatically. OpenCode falls back
to its default agent for an unknown or subagent-only name. See
[selection](running.md#select-a-native-agent).

## Native attachments

| Agent | Native mapping | Supported input |
| --- | --- | --- |
| Codex | Repeated `--image=PATH`, after the `-` that reads the task from stdin | Images; comma-free paths. |
| Hermes | `--image=PATH` | One image per query. |
| Copilot | Repeated `--attachment=PATH` | Images and native documents. |
| OpenCode / Kilo | Repeated `--file=PATH` | Files; public attachments reject directories. |
| Pi | Repeated `@PATH` | Images and text files; Pi adds native text wrappers and skips empty files. |

Other agents reject nonempty `attachments`. `prat list agents --json` exposes `attachments`,
`attachment_types` and `attachment_max_count` (one for Hermes; null means no Pratfall count cap).
`attachment_types` lists tokens: `image` is an image file, `document` a native document type the
agent reads itself, such as PDF, `text` a UTF-8 text file, and `file` any file the agent accepts.
Codex and Hermes report `image`, Copilot `image` and `document`, OpenCode and Kilo `file`, and Pi
`image` and `text`.
Native formats, model support and limits still apply. Pratfall only checks regular-file readability;
it does not decode images or turn attachments into prompt text. Native agents read the canonical
file paths after validation, without a snapshot. See [attachment input](running.md#native-attachments).
