# Reasonix 2.37.0

**Evidence recorded:** 2026-09-11, refreshed against 2.37.0 on 2026-10-13.
**Method:** Static primary-source and package inspection; native agents were not executed.

## Native contract

The npm distribution now installs the maintained 2.x terminal CLI. Version 2.37.0 keeps the
one-shot invocation and core JSON result used by the adapter. Source moved to
`internal/frontend/cli/`; this audit inspected the release sources, not a native execution.
Install `npm install -g reasonix@2.37.0`, then run `reasonix setup` separately.

The pinned [run parser](https://github.com/esengine/DeepSeek-Reasonix/blob/v2.37.0/internal/frontend/cli/cli.go)
establishes `reasonix run --output-format json` with plain stdin, which the native reader trims.
`--model` selects a configured provider name, and `--effort` passes a session effort override
whose accepted levels depend on that provider. Pratfall knows the value count of `--max-steps` and
`--permission-mode` (one value each), plus `--show-thinking` (zero). Max steps counts native
rounds and is not normalized to max_turns. Prompt/print/output/events, model/effort, dir,
resume/continue/copy/takeover, serve and administrative selectors are reserved or rejected;
config, profile, preset and agent-composition flags pass as native arguments.
Version probing uses `--version`. The [versioned CLI guide](https://github.com/esengine/DeepSeek-Reasonix/blob/v2.37.0/docs/CLI.md)
defaults to `auto` only for a trusted workspace with working write-confining sandbox support;
otherwise it uses `ask`. Headless ask mode refuses writes. Pratfall adds no approval override and
configures no providers. Native `--permission-mode plan` requires an interactive
session and exits 2 from `run`; explicit passthrough reports that native failure as
`native_exit` with `native_exit_code: 2`, and Pratfall exits 1 because 2 is its own usage code.

The [whole JSON result](https://github.com/esengine/DeepSeek-Reasonix/blob/v2.37.0/internal/frontend/cli/run_output.go)
and [completion classification](https://github.com/esengine/DeepSeek-Reasonix/blob/v2.37.0/internal/frontend/cli/run_completion.go)
require type result, a result string and a known subtype/is_error combination. Only success/false
completes successfully. Version 2.37.0 emits success/false or error_during_execution/true.
The decoder also retains older incomplete_read, recovery_paused and completion_uncertain
handling for 1.x compatibility. Pratfall retains result text and usage on failures.

Current native readiness failures can still be success/false with exit zero. This is completion,
not a guarantee that the requested task was achieved. Untrusted-folder refusal exits 4, even when
its JSON envelope says success. Native nonzero status remains authoritative;
see [run verdicts](https://github.com/esengine/DeepSeek-Reasonix/blob/v2.37.0/internal/frontend/cli/run_verdict.go).

Input/output and cache_read_input_tokens are native counts. Cache_creation_input_tokens is filled
from CacheMissTokens, so cache-write usage remains unknown. The estimated bit is telemetry;
Pratfall does not calculate replacement counts. Total_cost_usd aliases total_cost in its reported
currency, so cost_usd stays null. Reported models are unavailable. Whole-document bounds apply;
excessive nesting/numeric width, nonfinite numbers and invalid Unicode produce normalized errors.
These contracts were statically checked on 2026-09-11 before accepting fake executable fixtures.

## Removed `--fail-on-unverified` (verified 2026-11-11 against 2.58.0)

The [2.58.0 release notes](https://github.com/esengine/DeepSeek-Reasonix/blob/v2.58.0/release-notes/studio/2.58.0.md)
say: "Removed `--fail-on-unverified` and `agent.host_verification`; old configs carrying them
still load (8c785fa4b)." Pratfall no longer lists the flag as a known native option. Like any other
unknown flag it still passes through, and Reasonix 2.58.0 or newer reports it.

## Implementation

- [Pratfall adapter](../../src/pratfall/adapters/reasonix.py)
- [Shared execution boundary](../execution.md)
- [Interface comparison and evidence scope](overview.md)
