# Pi

Verified on 2026-09-18 against official **v0.85.1** source and the installed package's static
files. No authenticated inference was run. The current package is
`@earendil-works/pi-coding-agent`; the former `badlogic/pi-mono` repository redirects to
[earendil-works/pi](https://github.com/earendil-works/pi/releases/tag/v0.85.1).

## Invocation and controls

Pratfall runs `pi --print --mode json` and sends the composed prompt through stdin. Pi trims leading
and trailing stdin whitespace. Stdin avoids the native positional `@file` interpretation.
The [argument parser](https://github.com/earendil-works/pi/blob/v0.85.1/packages/coding-agent/src/cli/args.ts)
requires separate values for built-in flags: `--model VALUE`, not `--model=VALUE`. Pratfall
translates accepted native `--flag=value` forms into separate argv entries without splitting value
contents.

| Public control | Native mapping |
| --- | --- |
| `model` | `--model VALUE`, including `provider/model` patterns |
| `effort` | `--thinking off|minimal|low|medium|high|xhigh|max`; native model limits apply |
| `attachments` | Repeated `@ABSOLUTE_PATH` arguments |

Pi's native `--tools` and `--exclude-tools` pass as native arguments. They apply to built-in,
extension and custom tools; exclusions apply last. Names are exact, comma-separated and
JavaScript-trimmed by Pi. Tool filters do not sandbox the process.
See [SDK selection](https://github.com/earendil-works/pi/blob/v0.85.1/packages/coding-agent/src/core/sdk.ts)
and [session filtering](https://github.com/earendil-works/pi/blob/v0.85.1/packages/coding-agent/src/core/agent-session.ts).

Native passthrough supports provider selection (refused while the profile sets `provider`),
`--api-key`, system/append prompts, tool filters, `--extension`/`-e`, `--skill`,
`--prompt-template`, `--theme`, `--name`/`-n`, disabling extensions/skills/prompt templates/context
files, `--offline`, and `--no-session`. Pi v1.9.1 matches built-in flags exactly, so these take a
separate value; `--skill=x` reaches Pi as two words. Pratfall reserves
prompt, output, model, thinking and session-resumption controls. Other options pass as single
tokens (Pi hands unknown `--NAME=VALUE` flags to extensions); positional arguments are rejected. Native session saving, authentication, extensions and permission behavior remain
Pi's own; no automatic approval flag is added.

Public instructions are unsupported because Pi can interpret a string as an existing filename.
The [resource loader](https://github.com/earendil-works/pi/blob/v0.85.1/packages/coding-agent/src/core/resource-loader.ts)
contains `if (existsSync(input))` followed by `return stripBom(readFileSync(input, "utf-8"));`.
Explicit append sources also replace discovered `APPEND_SYSTEM.md` sources. Native passthrough
keeps these semantics, for example `prat pi "review" -- --append-system-prompt rules.md`.
There are no verified public directory, persona, schema, fast-mode or budget mappings.

## Attachments

The [file processor](https://github.com/earendil-works/pi/blob/v0.85.1/packages/coding-agent/src/cli/file-processor.ts)
loads recognized images as images and other files as UTF-8 text with a `<file name="...">` wrapper.
Empty files are skipped. Pi appends these native text wrappers to its trimmed stdin message.
Pratfall validates regular readable files and passes canonical paths; native format and model limits
remain authoritative.

Pi [normalizes paths](https://github.com/earendil-works/pi/blob/v0.85.1/packages/coding-agent/src/utils/paths.ts)
before checking existence, converting U+00A0, U+2000–U+200A, U+202F, U+205F and U+3000 to ASCII
spaces. Pratfall rejects those characters in both selected paths and canonical symlink targets so a
validated attachment cannot silently select another existing file. See
[path lookup](https://github.com/earendil-works/pi/blob/v0.85.1/packages/coding-agent/src/core/tools/path-utils.ts).

## Output, completion and accounting

The [JSON guide](https://github.com/earendil-works/pi/blob/v0.85.1/packages/coding-agent/docs/json.md)
says: “`message_end` contains the final authoritative message.” Pratfall retains the latest
assistant message's text blocks and ignores reasoning, tool calls, tool results, streaming deltas
and repeated snapshots in `turn_end` / `agent_end`.

Completion requires `agent_settled` and an assistant message. `agent_end` may precede native retry
or compaction continuations, so it alone is insufficient. Failed attempts followed by successful
native retries do not poison the final result. Pratfall adds no retries. The
[session loop](https://github.com/earendil-works/pi/blob/v0.85.1/packages/coding-agent/src/core/agent-session.ts)
emits settlement after retry/compaction/queued-followup processing.

An assistant `stopReason` of `error` or `aborted` produces a normalized provider error, even when
Pi exits zero. [Print mode](https://github.com/earendil-works/pi/blob/v0.85.1/packages/coding-agent/src/modes/print-mode.ts)
only converts those message states to nonzero exits in text mode. A final error without text retains
the previous completed assistant text as partial output. Invalid or unfinished streams fail with a
protocol error; output remains bounded by the shared consumer limits. A final `length` stop
reason (the output token limit) is also a provider error; its truncated text remains partial
output, matching OpenCode's `length` and Grok's `max_tokens` handling.

Pratfall sums assistant `message_end` usage exactly once across attempts and turns: `input`,
`output`, `cacheRead`, `cacheWrite`, and native USD `cost.total`. Repeated lifecycle snapshots are
not summed. Missing usage or cost makes that run total unknown. Distinct assistant `model` IDs
populate `reported_models`; the requested model stays separate. These totals cover emitted assistant
messages, not unreported native work such as compaction or extension-owned inference. Source:
[message types](https://github.com/earendil-works/pi/blob/v0.85.1/packages/ai/src/types.ts).

## OpenRouter provider (recorded 2026-11-21)

With `provider = "openrouter"` Pratfall passes `--model openrouter/MODEL`, adding the prefix only
when the model lacks it. A provider run without a model fails before launch. Pi reads its own
OpenRouter credentials. Not live-verified; the live check is pending.
