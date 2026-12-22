# 0010 — Fail a broken config entry only where it is used

**Status:** accepted

**Recorded:** 2026-12-22

## Context

A global config holds a dozen profiles that cron jobs and scripts call by name, and a project may
add a `.pratfile` of its own. Four problems shared one question: how much of the user's work
should one wrong entry stop?

- A user adds a Codex profile with `max_turns = 5`, copied from a Claude one. Every command then
  failed with `profiles.bad.max_turns: …`, exit 2: `prat cc`, `prat list profiles`, `prat doctor`
  and `prat config validate`. The same happened for a profile whose `extends` names no profile, and
  whenever a release dropped a setting. `config validate` on a file with three bad profiles named
  only the first.
- A user's global config has a profile named `goose`, their own name for a Codex profile. A release
  adds the Goose agent, and the config fails to load with `name is reserved`, so every command and
  every cron job fails, not only `goose`. The same follows whenever a release adds an agent, an
  alias or a command.
- A trusted repo's `.pratfile` defines its own `review`, replacing the global one. Every cron job
  in that repo got a "replaces the profile" warning on every run, for a deliberate override.
- A team lead wants a shared `.pratfile`. `prat config init` writes the personal global file, so
  they had to know to type `--config .pratfile`. Someone in their home folder who
  typed the obvious `prat config init --local` got `~/.pratfile`, which every folder under home
  discovers, so every prat command there failed as untrusted; trusting `~`, as the hint suggested,
  then trusted every repository cloned under it.

## Decision

Ruled in the 1.5.0 release review (S-50, S-51, S-25, S-53, Q-44 (a), S-56, S-56a, S-14); shipped
in 1.4.0, except the handling of a name that collides with a built-in, which shipped in 1.3.0.

**A broken profile fails only when it is used.** The file-level errors (TOML syntax, an unknown
key, a wrong type, a bad profile name and `version`) still fail every command that loads the
config: runs, `prat list`, `prat help NAME` and `prat config validate`. `prat doctor` reports them
and exits 2, and `prat config path` and a bare `prat help` still work. An error that depends
on the agent or on another profile is deferred to the run that uses the profile: an agent that
cannot take a setting, a missing or cyclic `extends`, a reserved flag in `native_args`, and a
workflow step that names a broken profile. A profile that extends a broken one fails like its
parent. `prat list` and `prat help` for other names keep working with a broken profile present,
and `prat doctor` reports it and exits 2. `prat list` shows an unresolvable one with `broken; prat
config validate` in its FROM column.

**`prat config validate` checks every profile and workflow** and prints one line per problem, name
collisions first and then profiles and workflows in file order, exits 2 if there is any, and lists
them all under `--json`. It is the full check that
the lazy load leaves out.

**Values in `[defaults]` reach every agent a run selects.** A value an agent cannot take fails that
run, and a model the agent does not know fails in the agent. This applies to `model`,
`native_args` and `session_id` alike, so a global `model = "opus"` is legitimate for a user who
mostly runs Claude.

**A name that collides with a built-in costs only the colliding entry.** A profile or workflow whose
name is an agent name, an alias or a management command is left out of the loaded config, and every
run and `prat list` prints one warning until it is renamed: `profiles.goose is shadowed by the
built-in agent 'goose'; rename it`. Everything else keeps working. Selecting the shadowed name,
directly, through `extends` or as a workflow step, fails with that text and does not run the
built-in agent, since the user meant their profile. A management command runs as before. `config
validate` reports each collision and exits 2.

**A local `.pratfile` replaces a global profile of the same name whole, and the run warns only when
it uses the replaced name:** the selected profile or a profile in its `extends` chain, the `-t`
template, or a workflow and the profiles its steps use, once from the workflow and not per step.
The warning also precedes the error when the replaced profile is what makes the run fail. Other
selectors, `list`, `help`, `doctor`, `trust` and `config path` stay quiet; `config validate` prints
replacements as `note:` lines and exits 0 when nothing else is wrong.

**`prat config init --local` writes `.pratfile` in the current folder;** global stays the default.
It refuses, exit 2 and before creating anything, when the current folder is the home folder or one
that contains it, and a `.pratfile` found at or above home is reported untrusted with a pointer to
the global config instead of `prat trust`. `prat trust ~` still works when typed. It also refuses
when a `.pratfile` in a folder above already applies, and it never trusts the folder itself, only
prints the trust command.

**The name "profile" stays** for a named agent plus settings, including one that carries a prompt.

## Rejected alternatives

- **Strict loading with a full `validate`.** One mistake, or one upgrade that drops a setting,
  blocks all work.
- **Lazy loading with a warning on every command.** It is stderr noise on every cron run.
- **A hard error when a name collides with a built-in,** or letting the user's entry win over agents
  and aliases. The first stops every cron job on an unrelated release; the second would make
  `prat goose` mean something different in a user's config and in the documentation.
- **Never warn about a replaced profile,** or keep warning on every run. A pulled `.pratfile` could
  silently change what `prat review` runs; the other extreme gave every job two stderr lines about
  a deliberate override. Git, npm and docker compose stay silent about an override and offer a view
  of origins; `prat list` FROM, `prat help NAME` and `prat config path` are those views.
- **Refuse `model`, `native_args` and `session_id` in `[defaults]`,** or a per-agent
  `[agents.NAME] model`. The error on the agent that cannot take the value is easy to understand,
  and the first would need a second place to put the common case.
- **`--local` as the default,** so that a first-time user's profiles would hit the trust error and
  work in one folder only. **Or `prat init` for local and `prat config init` for global,** which
  reserves `init` as a name for every command and does not say which file is written. `init` stays
  a free profile name, and `prat init` suggests `prat config init` and `--local`.
- **Refuse only `--local` at home,** leaving a hand-made `~/.pratfile` steering users to
  `prat trust ~`; or also refuse `prat trust ~`, which blocks a deliberate choice.
- **Rename "profile"** to alias (clashes with agent aliases such as `cc`), preset (misses saved
  tasks), or task, recipe or script (miss prompt-less bases). Codex and the AWS CLI already use
  "profile", and a rename would touch every config and workflow step.

## Consequences

- A release can drop a setting or add an agent, alias or command without taking down a user's
  unrelated profiles or cron jobs.
- A broken profile is found by running it, by `prat config validate`, or by `prat doctor`, which
  reports it and exits 2; `prat list` keeps working and marks an unresolvable one `broken`. Scripts
  that need certainty run `prat config validate` first.
- A local profile with the same name as a global one hides the global one for runs in that repo,
  which is intended; a reader can see the replacement with `prat list`, `prat help NAME` and
  `prat config path`.
- Trusting a folder trusts every `.pratfile` under it, which is why a `.pratfile` at or above home
  is never suggested for trust. See [trust a `.pratfile`](../user/profiles.md#trust-a-pratfile).
- Profile merging and replacement rules are in
  [merge global and local settings](../user/profiles.md#merge-global-and-local-settings).
