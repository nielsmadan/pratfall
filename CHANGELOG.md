# Changelog

All notable user-facing changes to Pratfall. While the project is on `0.x`, breaking changes may
land in a minor release and are called out explicitly.

`curtains` writes each release's section from its commit messages when the release is cut.
Don't edit this file by hand or add an `Unreleased` section; `curtains` refuses to release while
one is present.

## 1.5.1 - 2026-12-25

### Fixes

- Harden Homebrew formula test, sdist includes, and release workflows
- Harden installed QA harness isolation, completion checks, and catalog parity
- Harden runner cleanup, signal handling, poll writes, and consumer limits
- Harden config file selection, trust checks, and option parsing
- Forward schema numeric limits and streamline prompt helpers
- Harden workflow supervision, result parsing, and dry-run escaping
- Harden adapter error handling, shared helpers, and contract test parity
- Harden CLI escaping and flags and tighten layering and helpers
- Unify CLI error guards, stream cleanup, registry metadata, and env threading

## 1.5.0 - 2026-12-22

### Features

- Make prat doctor report every config problem and exit non-zero on problems
- Add fish shell completion
- Colour the prat label on error and warning lines
- Warn that Cursor saves the model from --model as its default

### Fixes

- Move the 1.4.0 upgrade notes into their own section
- Name only the status and reported failure in a failed agent's closing line
- Report an agent killed by a signal as an error naming the signal
- Name the signal that killed a doctor version probe
- Complete only the run flags the selected agent supports
- End a run with one closing line that reads its duration
- List only an agent's supported run options in its help and drop nested step labels
- Give every help page one layout with a commands section
- Stop the agent on SIGHUP and keep inherited ignored signals ignored
- Name the real cause when the agent process cannot start or be supervised
- Truncate a large --trace instead of failing the run
- Quote the workflow name in its completion notification
- Load a .pratfile linked to the global config as the global config
- Refuse a .pratfile another user owns and trust only folders other users cannot write
- Escape control characters in config path lines
- Report every config file that fails to load in config validate and doctor
- Drop blank lines that Copilot tool calls added before the answer
- Accept Pi's skill, extension, theme and other value flags
- Refuse --pure and --log-level that OpenCode 2 rejects
- Note OpenCode profiles that OpenCode 2 would refuse in config validate and doctor
- Probe OpenCode's version with the profile env and report a probe signal as native_signal
- Report a missing end-of-stream event as protocol_error at any retained size
- Name the byte limit, the agent and the rejected model in adapter errors
- Reserve Cursor's --worktree-base
- Name agents by their catalog label and word adapter errors one way
- Suspend prat with the prompt editor on Ctrl-Z and resume the edit
- Clean up the prompt draft and schema snapshot when the terminal hangs up
- Name the flag and the file in prompt and schema input errors
- Name the rejected value and suggest a near match in config errors
- Label workflow config errors by their key path
- Word the advice for a .pratfile in or above HOME one way
- Expand ~ in config and trust paths from the same HOME as the run
- Document fish completion as a file, argv visibility and synthesized step keys
- Word the workflow backstop and budget messages like other limits
- Check the agent executable before opening the editor
- Build a workflow step's pre-flight through the single-run path
- Check the profiles of the files that load when another config file fails
- Wait briefly for stderr after a --progress run instead of dropping its output
- End a --json run with a closing line whenever it printed a launch line
- Drop the duration from the timeout closing line
- Show long help settings below the settings table
- Take management flag completions from the parser
- Report a missing OpenCode executable like other agents
- Refuse a run flag on a workflow before checking its value
- Name the input a workflow that takes none was given
- Size-check a marked workflow step before launch with markers counted as zero bytes
- Expand ~ in run and config paths from the run's HOME
- Expand ~ in --file= and --context= values
- Let the last of repeated -t flags win
- Name the flag the user typed in conflict messages
- Say -x returns the body of the first fenced code block
- Word version probe timeouts and spawn failures as version probe failures
- End an interrupted doctor --versions with check interrupted
- Escape control and bidi characters in dry-run text and prat lines
- Format every run duration the same way, rounding half up
- Name the agent in the closing line of a zero-exit provider error
- Correct list and help output for broken profiles, commands and paths
- Keep bash completion values whole and name the shells on an unsupported one
- Show each-step options by one default rule in help and dry-run
- Wait up to a second for a slow reader after a workflow's last step
- Name the duplicate key or nonfinite number that makes JSONL invalid
- Drop a blank session id reported by Droid or Kimi Code
- Name where a prompt limit is set and which workflow rejects extra words
- Say in --help that --timeout 0 also turns the deadline off
- Make the demo recorder pass its config with --config and time stages itself
- Use list commands in the configuration examples
- Correct completion and version probe notes in getting started
- Mention workflows in the user guide index
- Correct Goose turns, Amp fast mode and Codex attachments in the agents guide
- Link the agents guide to the per-agent reference pages
- Stop listing Copilot as accepting a session id
- List Pi among the streaming adapters in the running guide
- Name current commands that skip extra-directory checks
- Say the Goose dry run shows the stdin prompt
- Match the dry-run example to the review template
- Give exit codes their own section in the running guide
- Describe the settings table and long values on selector help pages
- Note that a truncated stderr can end without a closing line
- Correct small details in the running guide
- Move the upgrade notes into their own guide
- Correct the profiles guide on linked config, load errors, trust, extends and env
- Say which workflow mistakes fail every command
- Document the run shape of a workflow's own config errors
- Correct small details in the workflows guide
- List every failure status in the JSON conventions
- Make the JSON examples match real results
- Name every key of the dry-run JSON preview
- Note the reworded prompt-limit and JSON errors in the 1.5.0 upgrade guide
- Name the duplicate key and NaN in whole-document JSON errors
- Name the limit's origin when a workflow step's input is too large
- Refuse a .pratfile symlink owned by another user
- Match the --dry-run help to the README wording
- Say Droid reports only a non-blank session id
- Replace the Droid page's audit sandbox detail with its authentication facts
- List Kilo's native --file and Qwen's --include-directories as known flags
- Note Vibe's spaced --agent value and Claude's inline schema argv limit
- Apply Linux's 128 KiB argument limit and name E2BIG at launch
- Drop trailing line breaks from Antigravity output
- Warn in workflow previews when a Cursor step sets a model
- Drop trailing line breaks from every agent's output
- Subtract the prompt flag from Linux's argument limit and print it in bytes
- Show the .pratfile replacement warning when a replaced profile breaks a run
- Suggest commands for selector typos and tidy argument messages
- Report invalid agent JSON with its position and an agent's own error as the error
- Name OS errors in plain words without Python's errno text
- Keep paths and plain reasons in the last few error messages
- Show an OpenClaw error once when its text repeats the answer
- Preserve prompt prefix lengths in QA limits (#24)

## 1.4.0 - 2026-12-09

### Features

- Fail a broken profile only when it is used
- List every config file in effect in prat config path
- Set agent environment variables from a profile env table
- Route supported agents through OpenRouter with provider and --provider
- Write a commented starter config from prat config init
- Create a local .pratfile with prat config init --local
- Set the prompt limit with max_prompt, 4 MiB by default
- Show the prompt in --dry-run output
- Show each step's invocation and prompt in a workflow dry run

### Fixes

- Include uv.lock in the sdist
- Warn about a replaced profile only on runs that use it
- Describe config init --config as the file to create
- Name the malformed placeholder text and line in a template error
- Read the OpenRouter key from the profile env as well as prat's environment
- Refuse a local config in the home directory and stop suggesting trusting it
- Raise the open-file limit for workflows and explain running out of open files
- Say where a refused workflow flag belongs
- Check every workflow step and the agent executable before launching or dry-running
- Skip the prompt-size check for a workflow step whose prompt holds a marker
- Report attachment types as shared tokens
- Give config validate --json one shape for pass and fail

## [1.3.0] - 2026-11-21

### Features

- Refuse a separate flag value that starts with a dash
- Let the last of --fast/--no-fast and --notify/--no-notify win
- Accept --prompt TEXT like other value flags
- Read stdin beside an explicit prompt only through --context -
- Raise the prompt limit to 8 MiB for agents that read stdin
- Pass any native flag that prat does not control
- Remove --max-ai-credits in favour of Copilot's native flag
- Map fast mode for Amp
- Stop passing --session-id to Copilot, where a reused id resumes
- Raise the default timeout to an hour and let none or 0 turn it off
- Append arguments after -- to a profile's native arguments
- Remove --tools and --disabled-tools in favour of each agent's native tool flags
- Remove --native-agent in favour of each agent's native --agent flag
- Reserve only the native flags that would break a run

### Bug Fixes

- Name 1.2.0 as the release that removed OpenHands and iFlow
- Name the rejected value in run option number errors
- Say how to quote extra prompt words and name the source of empty input
- Drop the Reasonix --fail-on-unverified flag that 2.58.0 removed
- Word the --cwd directory error like the other path options
- Place prat's own prompt token before native arguments for Kimi, Codex and Cursor
- Show an off timeout as none in text and 0 in every JSON view

## [1.2.0] - 2026-11-08

### Features

- Add prompt parameters to profiles and templates
- Add workflows with parallel fan-out and merges
- Fan out workflow steps over output items with a queue
- Add max_items and overflow to workflow fan-out
- Refresh native agent integrations
- Support opencode 2
- Trust folders with prat trust and find .pratfile in parent directories
- Add prat trust --list and --revoke and reject --config
- Rename --attach and --disable-tools to match their config keys
- Make trust list and schema_transport JSON follow the conventions
- Show launch and finish lines only when stderr is a terminal
- Exit 1 when a native status collides with prat's reserved exit codes
- Name flags and rejected values in errors and suggest near matches
- Write every error message in one lowercase style without trailing periods
- Tighten near-match suggestions and name agents removed in 0.9.0
- Add selector-aware help and describe each management command
- Fail a run without a selector unless bare prat runs at a terminal
- Add prat help and prat version commands
- Replace the listing commands with prat list and show full selector help pages
- Print help pages as JSON with --json
- Drop only the profile or workflow a built-in name shadows

### Bug Fixes

- Keep opencode partial output when the text budget is exceeded
- Treat pi output token limit as a provider error
- Ignore qwen child results in plain mode
- Apply functional review findings
- Resolve test review findings
- Require trust for a local .pratfile and harden workflow output
- Fail at once when prat __step is typed at a terminal
- Print a selected shadowed name's collision once
- Match release QA to the 1.2.0 help and error text

## [1.1.0] - 2026-10-13

### Features

- Add bash and zsh shell completion

## [1.0.0] - 2026-10-11

### Features

- Request and report native session ids
- Profile file references and composition
- Add completion notifications
- Add command_prefix to wrap every agent command
- Add whodunit README demo

### Bug Fixes

- Sanitize streamed session ids

## [0.9.1] - 2026-09-19

### Features

- Add grok build adapter
- Add native output tracing
- Combine piped input with explicit prompts
- Add named prompt templates
- Add repeatable context files
- Extract fenced code from responses
- Compose prompts in an editor
- Add extra workspace directories
- Add appended agent instructions
- Add native tool availability controls
- Add native agent selection
- Add native file attachments
- Add structured schema output
- Support codex and qwen schemas
- Add pi support
- Accept codex native config overrides

### Bug Fixes

- Ship py.typed marker
- Normalize recursion and numeric overflow in the older decoders
- Apply one JSON strictness rule to every whole-document decoder
- Normalize unexpected failures instead of printing a traceback
- Report rejected native arguments as invalid_arguments
- Report command-line option rejections as invalid_arguments
- Bound max_turns to the native u32 range
- Stop pinning the dry-run preview against a saturated pipe
- Stabilize release test diagnostics

## [0.9.0] - 2026-09-13

### Features

- Add agent profiles
- Run Claude and Codex prompts
- Add five agent adapters
- Complete agent adapters
- Read prompts from files and pipes
- Add fast mode and version diagnostics
- Report native accounting and partial answers
- Stream agent output with live progress
- Expand supported coding agents
- Simplify agent selectors
- Merge local and global configuration

### Bug Fixes

- Harden pratfall
- Create pytest basetemp parent so a fresh checkout can run the suite (#1)
- Harden cli failure handling

[1.3.0]: https://github.com/nielsmadan/pratfall/compare/v1.2.0..v1.3.0
[1.2.0]: https://github.com/nielsmadan/pratfall/compare/v1.1.0..v1.2.0
[1.1.0]: https://github.com/nielsmadan/pratfall/compare/v1.0.0..v1.1.0
[1.0.0]: https://github.com/nielsmadan/pratfall/compare/v0.9.1..v1.0.0
[0.9.1]: https://github.com/nielsmadan/pratfall/compare/v0.9.0..v0.9.1
[0.9.0]: https://github.com/nielsmadan/pratfall/tree/v0.9.0

