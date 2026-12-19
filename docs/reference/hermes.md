# Hermes

**Evidence recorded:** 2026-09-09, with accounting updates on 2026-09-10.
**Method:** Source inspection and native observations where explicitly described below.

**Baseline:** Native package version not recorded; linked upstream sources define this contract.

## Native contract

Do not use `hermes -z` as the default. [oneshot.py](https://github.com/NousResearch/hermes-agent/blob/main/hermes_cli/oneshot.py)
unconditionally enables `HERMES_YOLO_MODE` and `HERMES_ACCEPT_HOOKS`. Pratfall's `chat --oneshot` is
chat's separate boolean that answers a `--query-file` query and exits; it does not route through
oneshot.py. The 2026-10-13 source
now returns 2 for failed, partial, or explicitly incomplete results; the earlier claim that a
nonempty failed result can exit zero is stale. The quiet chat path preserves the separate explicit `--yolo` control,
prints final response text on stdout and diagnostics/session id on stderr, checks `result.failed`
for exit 1, and exits 130 on interruption. Quiet output has no usage JSON, so usage is null.

The [CLI reference](https://hermes-agent.nousresearch.com/docs/reference/cli-commands), rechecked
2026-10-13, also documents `chat --format stream-json` with `--query-file`. Its terminal result
contains text, exit code, session ID, and token counts; initialization includes the model.
Pratfall currently selects the quiet text path and does not consume this structured alternative.

Current parser and dispatch source verifies that chat accepts `--reasoning`, forwards it through
`cmd_chat`, and applies it to this run. Pratfall accepts only the canonical values
`none|minimal|low|medium|high|xhigh|max|ultra`, because Hermes otherwise warns and retains its
default for an unknown value. `--max-turns` remains the native tool-loop limit. `--run-budget` is
a separate native wall-time hint available through trusted native arguments, not a token cap.

## Sources

- [CLI docs](https://hermes-agent.nousresearch.com/docs/reference/cli-commands)
- [source](https://github.com/NousResearch/hermes-agent/blob/main/cli.py)

## Implementation

- [Pratfall adapter](../../src/pratfall/adapters/hermes.py)
- [Shared execution boundary](../execution.md)
- [Interface comparison and evidence scope](overview.md)

## Native attachments (verified 2026-09-18)

Current [parser source](https://github.com/NousResearch/hermes-agent/blob/main/hermes_cli/_parser.py)
declares `add("--image", help="Optional local image path to attach to a single query")`.
It is a scalar argparse option: repeated values would retain only the last. Pratfall therefore
accepts one public image, emits `--image=PATH`, and rejects larger arrays before reading prompt
input. The existing `--query-file -` task transport stays independent. Active attachments conflict
with native `--image`; native-only use remains accepted.

Evidence was inspected from upstream main on this date; no native execution was performed.
Native image formats, decoding and vision-capable model requirements remain authoritative.

## OpenRouter provider (verified in source 2026-11-21)

With `provider = "openrouter"` Pratfall passes `--provider openrouter` before `--model`. Upstream
[_parser.py](https://github.com/NousResearch/hermes-agent/blob/main/hermes_cli/_parser.py) gives
`chat` a `--provider` option: "Inference provider (default: auto). Built-in or a user-defined name
from `providers:` in config.yaml." A native `--provider` is then refused. Hermes reads its own
OpenRouter credentials. Not live-verified; the live check is pending.
