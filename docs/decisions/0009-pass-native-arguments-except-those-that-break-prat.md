# 0009 — Pass native arguments except those that break Pratfall

**Status:** accepted

**Recorded:** 2026-12-22

## Context

With [ADR 0007](0007-add-a-public-flag-only-for-a-shared-value.md) and
[ADR 0008](0008-remove-controls-with-no-shared-meaning.md), native arguments (`-- …` and a
profile's `native_args`) became the route for every control without a shared meaning. Four
situations showed where that route fell short.

- **New native flags.** An Amp user wants Amp's new fast mode before Pratfall maps it:
  `prat amp "…" -- --fast` failed with `unknown native option; use a trusted executable wrapper`.
  Each adapter held an allowlist of known flags, and a survey found the lists stale in both
  directions within two months: Amp `--fast` refused, and Reasonix's removed `--fail-on-unverified`
  still accepted.
- **Flags a user types on purpose.** A Cursor user runs `prat cursor "fix the test" -- --trust` on
  a fresh clone, as they would type `agent -p --trust`, and Pratfall refused it as "controlled by
  prat" though Pratfall never sets `--trust`. Flags that persist native state or select a config
  file were reserved for some agents and not for others, with no stated line.
- **A guard that disappears.** Once tool limits moved into `native_args`, a read-only profile held
  its guard as `native_args = ["--disallowedTools=Bash"]`. Running
  `prat base "…" -- --strict-mcp-config` replaced the profile's list whole, so one extra native
  flag silently removed the guard.
- **A forgotten value.** A Kimi user runs `prat kimi "fix the flaky test" -- --environment-cwd` and
  forgets the path. Pratfall's own `--prompt=…` followed the native arguments, so, by reading
  Kimi's parser, it takes the prompt as the directory and Kimi gets no prompt, instead of reporting
  a missing value.

## Decision

Ruled in the 1.5.0 release review (S-38, S-41, S-46, S-42); shipped in 1.3.0.

**Any native flag passes, except the ones that break Pratfall.** Each adapter keeps a short list of
flags with known arity and a reserved list. A dash token that is not reserved passes as one token,
`--flag`, `--flag=value` or `-xVALUE`; a known flag keeps its arity, so `--flag value` still works
for it. A bare word that is not a known flag's value is refused, with the hint to write
`--foo=bar`, because the agent could read it as a second prompt. Response files (`@file`) and a
second `--` are refused. The reserved list is the safety boundary, and it holds a flag only if it
breaks Pratfall's run: output format or streaming, prompt transport, interactive or server modes,
session, resume and fork flags and anything that moves files Pratfall reads, help and version, and
flags a public option sets. [Execution and adapter
boundaries](../execution.md#extending-an-adapter) lists the categories and the abbreviation,
cluster and spelling guards.

Flags that persist native settings, select a config file or profile, change permissions or retry
are the user's choice, as when they type the agent's command, and pass. Pratfall's rule against
native config changes covers what Pratfall's own options do.

**Arguments after `--` append** to the resolved profile's `native_args`, profile first. Every other
field still replaces. The profile's part is validated first and a failure blames the profile; the
combined list is then checked under the label "arguments after --", so a reserved flag typed on the
command line is still refused. A native flag a profile sets cannot be removed from the command
line; use another profile.

**Pratfall's own trailing token goes before the native arguments** where the agent's parser could
take it as a forgotten value: Kimi's `--prompt=TEXT`, and Codex's stdin marker `-`. Cursor's
`agent` subcommand goes before them and its prompt follows `--`. A forgotten value then reaches the
end of argv, where the agent's own parser reports it.

## Rejected alternatives

- **Keep the allowlist.** It always lags native releases and costs ongoing catch-up work.
- **Pass everything, including bare words.** Stray words become prompts, and the reserved
  conflicts return.
- **Also reserve every flag that persists state or retries.** It needs per-agent tracking, and it
  blocks real uses such as `--trust` in CI.
- **Keep the split that existed**, where some config selectors were reserved and others not. It had
  no stated line.
- **Let `--` replace a profile's `native_args`, and document that it drops profile guards.** The
  guard is the reason a profile carries native flags.
- **Document the argument order only**, or reorder all nine adapters whose prompt token trails. The
  first leaves a confusing failure and forces reserved-list workarounds for Kimi; the second puts
  six adapters whose parsers do not take a dash token as a value at risk for nothing.

## Consequences

- A new native flag works on the day an agent ships it, written `--flag=value` when it takes a
  value. The cost is that a misspelled flag reaches the agent, whose own parser reports it.
- Native flags may change the agent's saved settings, as when a user types them directly.
- A native parser that refuses a repeated flag can refuse a run whose `--` flag repeats a profile's
  flag. The per-run override of a pinned setting is a public field, as
  [ADR 0008](0008-remove-controls-with-no-shared-meaning.md) records for `--model`.
- Adding or auditing an adapter means checking its reserved list against the six categories, not
  tracking the agent's whole flag set. On Cursor, a forgotten value still takes the `--` before the
  prompt as its value, so Cursor's own "argument missing" message is not reached; the execution
  guide says so.
- ADR 0004 is unchanged: Pratfall still runs one agent once, with arguments as argv and no shell.
