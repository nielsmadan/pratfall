# Documentation

The [README](../README.md) is the main user manual. These Markdown references follow the Lean
profile: a few builder guides, plus separate user guides, external references, and decisions.

| I need to… | Start here |
| --- | --- |
| Install Pratfall, configure a profile, or run a prompt | [User guides](user/overview.md) |
| Change execution, decoding, or process cleanup | [Execution and adapter boundaries](execution.md) |
| Change workflow orchestration or the `__step` protocol | [Workflow orchestration](execution.md#workflow-orchestration) |
| Check a native agent's protocol, version baseline, or source evidence | [Native agent interfaces](reference/overview.md) |
| Prepare a release or maintain Homebrew distribution | [Release and distribution](release.md) |
| Re-record or re-render the README demo GIF (tooling, not docs) | [README demo](../demo/README.md) |
| Repeat installed-package checks | [Local package verification](release.md#check-installed-packages-locally) |
| Repeat the stub-agent, Linux container, or real-agent release checks and compare results | [Release QA](tests/release-qa.md) |
| Understand an accepted documentation or architecture choice | [Decisions](decisions/) |
| See what was left out of the current release and why | [Roadmap](roadmap.md) |
| Decide whether a native control gets a public flag | [ADR 0007](decisions/0007-add-a-public-flag-only-for-a-shared-value.md) |
| See which controls were removed for lacking a shared meaning | [ADR 0008](decisions/0008-remove-controls-with-no-shared-meaning.md) |
| Decide which native arguments Pratfall passes, and in what order | [ADR 0009](decisions/0009-pass-native-arguments-except-those-that-break-prat.md) |
| Decide when a broken or colliding config entry fails a run | [ADR 0010](decisions/0010-fail-a-broken-config-entry-only-where-it-is-used.md) |
| Change the prompt limit, the argument limit or the default timeout | [ADR 0011](decisions/0011-let-the-user-set-the-prompt-and-time-limits.md) |
| Change what a run prints, or the result fields a script reads | [ADR 0012](decisions/0012-keep-the-output-and-diagnostics-contract-small.md) |
| Change how a workflow validates, launches or stops | [ADR 0013](decisions/0013-validate-every-workflow-step-before-launching-any.md) |
| Change OpenRouter routing, `env` or `cost_usd` with a provider | [ADR 0014](decisions/0014-route-an-agent-through-openrouter-with-provider-and-env.md) |

## Maintenance

- Open work is tracked in the `pratfall` cadet project (`cadet project ls`), not in these docs.
- User and builder guides describe current behavior and follow code changes.
- `reference/` tracks external interfaces. Preserve evidence dates and versions; update them only
  after rechecking the corresponding source or probe.
- `decisions/` records accepted choices. Supersede an ADR with a new record rather than rewriting it.
- Keep repeatable verification commands in the relevant guide and results with release artifacts,
  except the manual QA procedures and baselines a later release compares against, which live in
  `tests/`.
- Harvest useful knowledge from completed plans, specs, reviews, and QA output, then remove them.
