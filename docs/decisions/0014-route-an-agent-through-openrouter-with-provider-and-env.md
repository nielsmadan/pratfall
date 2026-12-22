# 0014 — Route an agent through OpenRouter with `provider` and `env`

**Status:** accepted

**Recorded:** 2026-12-22

## Context

A user with an OpenRouter key wants Claude Code's harness on `openai/gpt-6.2-sol` without billing
their subscription. Doing it by hand takes a shell function that sets Claude Code's base URL, auth
token and API key variables and the model, and Codex needs five `-c` keys. Another user bills work
and personal runs to two OpenRouter keys and picks one per profile: `[profiles.cx-work]` sets
`provider = "openrouter"`, a model, and `env = { OPENROUTER_API_KEY = "${OR_WORK}" }`. With
`OR_WORK` set and no `OPENROUTER_API_KEY` in the shell, `prat cx-work --dry-run hi` was refused
with `needs OPENROUTER_API_KEY set to your OpenRouter key in prat's environment`, although Codex
would read the profile's key. After a live OpenRouter run, Claude Code also reported
`total_cost_usd` from its own price table, a figure unrelated to what OpenRouter charged.

## Decision

Ruled in the 1.5.0 release review (S-52, S-57, Q-43, D-18); shipped in 1.4.0.

**`provider = "openrouter"` plus `env`.** `provider` is a config key and a run flag, with one value,
`openrouter`; the model is an OpenRouter id on every supporting agent. Pratfall maps it per agent
without editing the agent's own config files, as the [agent guide](../user/agents.md#providers)
lists. `env = { NAME = "value" }` on profiles and `[defaults]` sets environment variables for the
agent; `${VAR}` expands from Pratfall's own environment, and previews show names, never values.
[ADR 0004](0004-no-retries-fallback-or-implicit-install.md) records the change this makes to
inherited authentication, and [ADR 0007](0007-add-a-public-flag-only-for-a-shared-value.md) records
why `provider` qualifies as a public key.

**The key comes from the final environment.** For Claude Code and Codex, Pratfall reads
`OPENROUTER_API_KEY` from the agent's environment: its own with the resolved profile `env` applied
after `${VAR}` expansion. Either source satisfies the check, and Claude's `ANTHROPIC_AUTH_TOKEN`
takes the same value. If neither has it, the run fails before launch with exit 2 and an error that
names the variable, in Pratfall's environment or the profile's `env`. A workflow's pre-flight
([ADR 0013](0013-validate-every-workflow-step-before-launching-any.md)) applies each step profile's
`env` the same way. The key's value never appears in `--dry-run`, `--json`, `--trace` or errors.

**`cost_usd` is `null` when the figure is the agent's own estimate.** With a provider set, an agent
listed in `ESTIMATED_COST_AGENTS` (Claude Code) reports `cost_usd: null`. The live check on
2026-12-20 confirmed that its figure comes from its own price table, not from what OpenRouter
billed.

## Rejected alternatives

- **Only `env`, or only `provider`.** `env` alone makes every user rebuild those variables, and
  `provider` alone leaves no way to pick a key per profile.
- **Ship `env` first and `provider` later, or the reverse.** The user asked for both together.
- **Reject `OPENROUTER_API_KEY` in `env` while a provider is set.** It removes the one key per
  profile that `env` exists for.
- **Document that the key must be in the shell.** It refuses a Codex setup that would work.
- **Pass the agent's estimate through as `cost_usd`.** It would report a number that is not what
  the user was charged.

## Consequences

- One key per profile works, and a shell key still works, for both agents that need one.
- A user who wants the real spend reads it from OpenRouter; `cost_usd` stays `null` for Claude Code
  with a provider, by design.
- Adding an agent that routes through OpenRouter is a mapping in its adapter and a line in the
  support table, not a new flag.
