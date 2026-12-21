# Claude Code

**Evidence recorded:** 2026-09-09, with accounting updates on 2026-09-10.
**Method:** Source inspection and native observations where explicitly described below.

**Baseline:** Claude Code 2.1.266.

## Native contract

A live read-only Haiku plan consultation with `--output-format json` returned one JSON object
with `type: result`, `subtype: success`, `is_error: false`, `result: STRING`, native usage and
modelUsage, duration fields, and `terminal_reason: completed`. Successful exit was 0.
Current help lists effort low/medium/high/xhigh/max; docs additionally describe model-dependent
ultracode. Model-name catalogs should not be frozen in pratfall.

The Agent SDK's `SDKResultMessage` is a union. Only the `success` arm has `result: string`.
The `error_max_turns`, `error_during_execution`, `error_max_budget_usd`, and
`error_max_structured_output_retries` arms instead have `errors: string[]`; both arms carry
native usage. Pratfall preserves those diagnostic strings in the normalized provider error and
retains usage. The error subtype is a semantic failure even when the native process exits 0.
A `success` result with `is_error: true`, such as `Not logged in · Please run /login`, is a
provider error whose message is the `result` text; Pratfall returns no answer for it.
Both result arms also expose `modelUsage` and `total_cost_usd`. Pratfall reports the ordered map
keys without inspecting unused per-model values, and passes through the finite nonnegative native
total without combining it with per-model figures.
Whole-document parsing is bounded and rejects duplicate keys, excessive numeric width/nesting,
nonfinite numbers and invalid Unicode anywhere in the document.

## Sources

- [CLI reference](https://code.claude.com/docs/en/cli-reference)
- [Agent SDK result type](https://platform.claude.com/docs/en/agent-sdk/typescript#sdkresultmessage)

## Implementation

- [Pratfall adapter](../../src/pratfall/adapters/claude.py)
- [Shared execution boundary](../execution.md)
- [Interface comparison and evidence scope](overview.md)

## Extra directories (verified 2026-09-18)

The [CLI reference](https://code.claude.com/docs/en/cli-reference) documents `--add-dir`
with `../apps ../lib` and requires existing directories. Pratfall forwards each resolved path as
an individual `--add-dir PATH` occurrence, preserving native file-access permissions.

Verification used primary documentation/source inspection and fake executable argv tests;
no authenticated native run was performed for this control.

## Appended instructions (verified 2026-09-18)

The [CLI reference](https://code.claude.com/docs/en/cli-reference) describes
`--append-system-prompt`: “Append custom text to the end of the default system prompt”.
Pratfall uses `--append-system-prompt=TEXT`, including for validated file contents, retaining native
built-in guidance. Existing native append text remains supported alone; an active public form
conflicts with native append text or file flags.

Verification used primary documentation/source inspection and fake executable argv tests;
no authenticated native run was performed for this control.

## Tool availability (verified 2026-09-18)

The [CLI reference](https://code.claude.com/docs/en/cli-reference) states: “The flag doesn’t affect
MCP tools”. `--tools` selects built-ins; an empty string selects none, but `EndConversation` can
remain while MCP tools remain. The native `default` preset selects the default set. Deny rules
via `--disallowedTools` / `--disallowed-tools` remove bare-name matches, while scoped rules such
as `Bash(rm *)` deny matching calls and retain the tool. `EndConversation` has a documented
exception while other tools remain.

The [official Python SDK transport](https://github.com/anthropics/claude-agent-sdk-python/blob/e773e44608c4873f30c8ebf78d69410e2a8b0901/src/claude_agent_sdk/_internal/transport/subprocess_cli.py)
constructs both `tools` and `disallowed_tools` with comma joins, and passes an empty string for an
empty `tools` list. `--allowedTools` differs: it grants automatic permission and can opt in
task-tracking tools.

Pratfall has no tool setting of its own; these flags pass as native arguments after `--` or in
`native_args`. Evidence is source inspection and fake argv tests, not an authenticated vendor run.

## Native agent selection (verified 2026-09-18)

The [CLI reference](https://code.claude.com/docs/en/cli-reference) describes `--agent` as:
“Specify an agent for the current session (overrides the `agent` setting)”. Native `--agent`
passes as a native argument; Pratfall has no setting of its own for it. Native `--agents`
definitions remain a distinct accepted passthrough option. Pratfall discovers no names and writes
no definitions. Native persona configuration, including permission behavior, remains authoritative.
Verification used documentation and fake executable argv tests, not authenticated execution.

## Session id (verified 2026-09-19)

The [CLI reference](https://code.claude.com/docs/en/cli-reference) documents `--session-id` as
"Use a specific session ID for the conversation (must be a valid UUID)". Pratfall forwards
`session_id` as `--session-id=ID` and applies no UUID rule of its own, leaving format errors to
the native CLI. Native-only `--session-id` stays reserved, so an active public value cannot be
shadowed.

The `--output-format json` result envelope carries `session_id`, which Pratfall reads into
`native_session_id`. A blank, non-string or NUL-bearing value is ignored rather than reported.
When the envelope never arrives - a native nonzero exit, a timeout, a signal - the requested id
is reported instead, because that is the only remaining way to locate the native transcript.
The [CLI reference](https://code.claude.com/docs/en/cli-reference) lists `--name` separately
from `--session-id`; it is accepted as a native passthrough for labelling a session in the
resume picker, and is a human label rather than the id. Pratfall neither sets nor reads it.
Verification used documentation and fake executable argv tests, not authenticated execution.

## Schema output (verified 2026-09-18)

The [headless guide](https://code.claude.com/docs/en/headless#get-structured-output) states that
structured output is in the `structured_output` field. Pratfall maps `--schema PATH` to inline
`--json-schema JSON` alongside its existing `--output-format json`. It validates and reads only
the selected source before acquiring input. Native-only `--json-schema` remains compatible;
an active public schema rejects the native duplicate. Because the schema travels inline in argv,
the operating system's argument-size limit may be reached before the 1 MiB schema file limit.

The [SDK error contract](https://code.claude.com/docs/en/agent-sdk/structured-outputs#error-handling)
says of success without structured output: “Treat that case as a failure as well.” Pratfall requires
field presence, accepts every JSON value including null, and does not require `result: string`
in schema mode. It retains native `error_max_structured_output_retries` diagnostics and accounting.
Ordinary mode keeps its string-result contract. Schema decoding errors clean the owned process
group after parent exit without overriding native exit, timeout or interruption precedence.

The same SDK guide establishes draft-07 validation and support for all basic JSON types;
`format` is an unenforced annotation. No additional Claude root restriction is imposed locally.
Native versions before 2.1.205 could silently ignore invalid schemas; a missing structured answer
still fails in Pratfall. Pratfall adds no retries, full schema validator or network reference
resolution. Evidence consists of official documentation and fake-process tests; no inference was
executed.

## OpenRouter provider (recorded 2026-11-21)

With `provider = "openrouter"` Pratfall sets `ANTHROPIC_BASE_URL=https://openrouter.ai/api`,
`ANTHROPIC_AUTH_TOKEN` from `OPENROUTER_API_KEY`, and an empty `ANTHROPIC_API_KEY` for the run, as
OpenRouter's [Claude Code guide](https://openrouter.ai/docs/guides/guides/claude-code-integration)
(fetched 2026-11-21) describes ("Provide your OpenRouter API key as
`ANTHROPIC_AUTH_TOKEN`", "Explicitly blank out `ANTHROPIC_API_KEY`"); the guide also says the setup
is "only guaranteed to work with the Anthropic first-party provider". `--model` passes the
OpenRouter id unchanged. Live runs on 2026-12-20 with `anthropic/claude-haiku-5.5` and
`deepseek/deepseek-v4.1-flash` passed. Claude Code computes `total_cost_usd` from its own price
table, not from OpenRouter's bill: it reported 0.11 USD for a one-line DeepSeek Flash reply. So
Pratfall reports `cost_usd` as null for every Claude Code run with a provider set, by design.
