# 0011 — Let the user set the prompt and time limits

**Status:** accepted

**Recorded:** 2026-12-22

## Context

Pratfall bounds two things so that a mistake does not run away: how large a prompt it sends and how
long an agent may run. Both started as fixed constants, and no constant suited every user.

- A user on a 1M-token model runs `git diff main | prat cc --context - "review this branch"`, and
  the diff is 1.1 MB. Every agent refused it at the original 1 MiB cap, with a message that did not
  say how large the prompt was. Another user on a 200k-token model wants an accidental 2 MB paste
  stopped. The cap exists to catch a binary, a wrong file or an endless stream, and it cannot tell a
  mistaken 3 MB log from an intended 1.1 MB diff; how much may go out unnoticed is the user's
  choice. A template's own text also had a separate 1 MiB cap, a leftover of the original one.
- Eight agents (Gemini, Copilot, Cursor, Kiro, Kimi Code, Warp, Devin and Grok) take the prompt as
  an argument. On macOS the argument and environment together are limited to 1 MiB. On Linux a
  single argument is limited to 128 KiB: in the container pass, a 127 KiB prompt reached the stub
  Gemini, while 129 KiB failed at exec with `cannot start executable 'gemini': [Errno 7] Argument
  list too long`, blaming the executable. Agents that pass `--prompt=PROMPT` or `--single=PROMPT`
  put 9 more bytes in the same argument, so a prompt just under the limit still failed.
- A user runs `prat cc "migrate the test suite to pytest"` on a real repo. Claude Code works for 11
  minutes, and at 600 s Pratfall kills it with `agent exceeded the 600 second timeout`, exit 124,
  leaving the tree half-edited. There was no way to say "no deadline": `--timeout 0` and `--timeout
  inf` were refused, so the user had to guess a large number. An unattended cron job still wants a
  backstop. Once off was possible, the same value appeared as `0`, `null` and `0.0` in different
  places, and `prat help` printed `timeout  0`, which reads as an immediate deadline.

## Decision

Ruled in the 1.5.0 release review (S-31, S-58, Q-04, Q-41, S-32, S-43); the timeout shipped in
1.3.0, `max_prompt` in 1.4.0 and the Linux argument limit in 1.5.0.

**`max_prompt` sets the prompt limit,** in `[defaults]` and in profiles, layered like any other
setting. The default is 4 MiB, about 1M tokens, which covers the long-context case; anything larger
cannot fit such a window. The value is a positive number of bytes or a string with a `k`, `m` or
`g` suffix in 1024 units, either case (`"512k"`, `"16m"`). `0`, `"none"`, negatives and floats fail
with the usual config error naming the file, key and rejected value. There is no `--max-prompt`
flag; a profile with a larger limit covers the one-off. The limit covers the final prompt: task,
context, labels and the `--edit` draft. Stdin and `--file` are read only up to the resolved limit,
so no read is unbounded. The error names the setting: `prompt is 5242880 bytes; the limit is 4 MiB
(built-in default); raise max_prompt to send more`. `prat help`, the dry-run preview and `prat
list` show the value with its source, and `--json` gives it in bytes.

**A template has no limit of its own.** It is part of the prompt, so the rendered-prompt check and
the config file size cap bound it.

**An agent that takes the prompt as an argument uses the smaller of `max_prompt` and a platform
limit.** The limit is 1 MiB, except on Linux, where it is 131071 bytes (one argument, including its
NUL) minus the length of the agent's prompt-flag prefix in that same argument. The message prints
the exact number of bytes with the reason. A bare prompt argument has no prefix to subtract.
Workflows check each step's own limit when the step launches, and the parent sizes its input check
and step spec buffer from the largest `max_prompt` among the workflow's steps.

**An `E2BIG` at exec for any other reason** (the whole command line over `ARG_MAX`) reads `the
command line for 'gemini' is too long for the system (E2BIG)`, not "cannot start executable". On
macOS a window where argument plus environment exceed `ARG_MAX` remains and is named by that
message.

**The default timeout is 3600 s,** and `none` or `0` turns the deadline off wherever a timeout is
accepted: `--timeout none`, `[defaults] timeout`, a profile's `timeout`. It layers like any value,
so `--timeout 600` on the command line restores a deadline over a profile that drops it. Off means
no runner deadline and no workflow step deadline or backstop; OpenClaw gets no native `--timeout`.
Negative numbers, `inf` and `nan` stay refused. Text output shows `timeout: none` everywhere, and
JSON shows a number (`0`, emitted as `0.0` in the dry-run), so it stays numeric and round-trips
with the accepted `timeout = 0`, while `null` keeps one meaning, "not set".

## Rejected alternatives

- **Keep the fixed 8 MiB and 1 MiB limits** and drop only the template cap. A 4 MiB default covers
  the 1M-token case; 8 MiB only admitted input that fails or is cut short, and a fixed value gave
  nobody a way to tighten it for a small model.
- **A `--max-prompt` run flag.** More surface; a profile covers the one-off.
- **Keep 1 MiB for every agent.** It blocks long-context models for input they can take.
- **Keep 600 s,** which kills ordinary long agent tasks, or **no default deadline,** so that a hung
  unattended run never ends.
- **Only `none` for no deadline.** `0` matches `timeout(1)` and was refused before, so no working
  value changes meaning.
- **`"none"` as a string in the JSON timeout field,** which mixes number, string and null, or
  keeping four forms of off with two meanings of `null`.

## Consequences

- Stdin agents' default limit fell from 8 MiB to 4 MiB; a user who sent larger input sets
  `max_prompt`. The [1.4.0 upgrade notes](../user/upgrading.md#upgrading-to-140) say so.
- On Linux a prompt for Gemini, Copilot, Kimi, Warp or Grok is limited to 131062 bytes and one for
  the other argument agents to 131071; a larger input goes to a stdin agent or a file the agent
  reads.
- A prompt just under a limit that passes the pre-launch check can still fail at exec on macOS; the
  E2BIG message says what happened.
- The 3600 s default is a backstop, not a promise: a user who supervises a run themselves sets
  `none`, and a cron job keeps a deadline by leaving the default.
- A new agent that takes its prompt as an argument declares its delivery mode and prompt-flag
  prefix in the adapter registry, so the limit follows from the declaration.
- User-facing details are in [Set options and limits](../user/running.md#set-options-and-limits)
  and [Supply a prompt](../user/running.md#supply-a-prompt).
