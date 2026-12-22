# 0008 — Remove controls that have no shared meaning across agents

**Status:** accepted

**Recorded:** 2026-12-22

## Context

[ADR 0007](0007-add-a-public-flag-only-for-a-shared-value.md) states when a native control earns a
public flag or config key, and its Consequences summarise the removals; this record holds the
per-control rulings behind them. Four controls predated that rule, and each one showed the same
failure from a different side:

- A user reads `prat cc --help` and sees `--max-ai-credits COUNT`, a Copilot setting. Claude Code
  refuses it with `--max-ai-credits: Claude Code does not support an AI-credit limit`. Of 24 agents,
  one declared the budget, and the flag only forwarded Copilot's own `--max-ai-credits=N`.
- A user keeps read-only advisor profiles for Claude (`tools = ["Read", "Grep", "Glob"]`), Pi
  (`["read", "grep", "find", "ls"]`) and Droid (`["Read", "Glob", "Grep", "LS"]`). Every list is in
  the agent's own vocabulary, so none carries from one agent to another, and the public key only
  renamed six native flags.
- A user defined a `reviewer` agent in Claude Code and runs `prat cc --native-agent reviewer`. The
  value is a name from that agent's own configuration, and Copilot and Vibe spell the same native
  flag `--agent`.
- A nightly script passes `--session-id` with a UUID derived from a ticket, so it can find each
  transcript. On night 2, Claude stops with `Session ID … is already in use`; Copilot instead
  reopens night 1's conversation and answers with its history in context, and the script cannot
  tell. One flag meant "new session" on two agents and "maybe resume" on the third.

## Decision

Ruled in the 1.5.0 release review (S-33, S-45, S-49, S-36, S-48); shipped in 1.3.0.

Apply ADR 0007 to each control and remove those that fail it:

- `--max-ai-credits` and `max_ai_credits` go: one agent supports it. Copilot users pass the native
  flag.
- `--tools`, `--disabled-tools` and `tools`, `disabled_tools` go: the values are each agent's own
  tool names. Each agent's native tool flags pass as native arguments.
- `--native-agent` and `native_agent` go: the values are each agent's own agent names, and a
  persona is pinned in a profile and switched by choosing another profile, not overridden per run.
  Native `--agent` passes for Claude, Copilot and Vibe.
- Copilot loses `--session-id` and `session_id`. The setting exists to locate a transcript, never
  to continue a conversation, and Pratfall runs one fresh session per run. Claude Code and Grok keep
  it, which is two agents with the same meaning. Copilot still reports `native_session_id`, and
  its native `--session-id`, `--resume` and `--continue` stay reserved.

`--model` stays, under the second paragraph of ADR 0007's decision. With `native_args = ["--model",
"gpt-y"]` in a profile and `-- --model gpt-x` on the command line, the two append, and Codex
refuses a repeated flag (`the argument '--model <MODEL>' cannot be used multiple times`). Tool lists
and personas are pinned and not overridden per run, so they do not qualify.

The threshold is two agents, not three. Three would also have dropped `--max-budget-usd` (Claude
Code and Vibe) and `--fast`, which only Claude Code and Codex supported at the time, before the
remaining controls had been re-surveyed. The re-survey then found Amp's fast mode, which 1.3.0
mapped.

A removed flag fails as an unrecognized argument, and a removed config key as an unknown field
naming the file and key; the upgrade notes give the per-agent native replacement.

## Rejected alternatives

- **Keep `--max-ai-credits` as is**, or show it only in `prat copilot --help`. The first prints a
  line in every agent's help that only one agent accepts; the second keeps the one-agent exception
  and still gives the control a Pratfall contract.
- **A translation table for tools** (`read`, `search`, `edit`, `shell`, `web` mapped to native
  names), or keeping `--tools` with native names and per-agent documentation. ADR 0007 records why
  a shared tool vocabulary fails.
- **Keep `--session-id` for Copilot and document the resume.** The same flag would mean "new" on
  two agents and "maybe resume" on the third.
- **Refuse a Copilot id that already exists.** Pratfall would have to read Copilot's session store.
- **Remove `--model` strictly.** A per-run override of a pinned model would fail on every agent
  that refuses a repeated flag, and a model change is daily use.

## Consequences

- A user with a removed setting must edit their config before upgrading; Pratfall does not rewrite
  user config. The 1.3.0 [upgrade notes](../user/upgrading.md#upgrading-to-130) name the native
  spelling for each agent.
- `prat list agents --json` no longer reports the `tools`, `disabled_tools`, `tools_empty`,
  `tools_scope`, `disabled_tools_scope` or `native_agent` capabilities, and Copilot reports
  `session_id: false` with `reports_session_id: true`.
- The per-agent tool flag names and caveats live in
  [native tool flags](../user/running.md#limit-tools-with-native-arguments), which keeps the table
  a public flag would have hidden.
- The removals depend on [ADR 0009](0009-pass-native-arguments-except-those-that-break-prat.md):
  native tool and agent flags only work as native arguments because unknown flags pass and a
  profile's `native_args` survive an extra `--` flag.
