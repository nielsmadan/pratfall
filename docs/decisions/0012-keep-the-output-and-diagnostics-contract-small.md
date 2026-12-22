# 0012 — Keep the output and diagnostics contract small and unambiguous

**Status:** accepted

**Recorded:** 2026-12-22

## Context

A user runs `prat cx "summarise the diff"` on a terminal and Codex fails with a four-line stack
trace on stderr. Pratfall relays the trace, then used to print a second line that repeated it with
literal `\n` escapes, followed by `prat: Codex finished with status error in 14ms` and `prat: Codex
exited with status 1`. The failure was reported twice, the trace was shown twice, and every `prat:`
line looked like the launch and finish lines around it.

A nightly CI job runs `prat cc --json "…"` and treats `status == "interrupted"` as a deliberate
cancel. The runner runs out of memory, the kernel kills Claude Code with SIGKILL, and the script
files the crash as a cancel. Another script finds a trailing newline on `output` for some agents
and not for others. Claude Code reports `Not logged in · Please run /login` as an error result, and
Pratfall printed it as the answer on stdout. A permission problem on the config file surfaced as a
Python exception repr.

Each case came from a different adapter or code path, and each ruled the same way: one rule for
every agent, stated once.

## Decision

Ruled in the 1.5.0 release review (S-67, S-75, S-73, S-68, Q-42, Q-44); shipped in 1.5.0.

**One closing line, with the time.** The agent's stderr is already on the terminal, so the closing
`prat:` line says that the agent failed, with what status, and after how long: `prat: Codex exited
with status 1 after 14ms`. When the agent reported the failure in its output stream instead, the
line appends that message: `prat: Claude Code exited with status 1 after 38ms; Not logged in ·
Please run /login`. A success on a terminal ends with `prat: Claude Code finished in 41ms` and
nothing else; a failure has no finish line. The duration suffix also applies to the other failure
lines that have a duration, and a piped failure line carries the time too. Workflow lines keep
their `workflow 'W' failed at step 'S':` prefix. The `--json` `error.message` keeps the agent's
stderr and provider detail, capped at 4,096 characters, because a JSON reader may never see stderr.
The text line comes from a private `summary` that the `__step` result carries to the parent and
that the public JSON strips.

**Colour only on the label.** On a stderr that is a terminal, the `prat:` prefix of a failure line
is bold red and of a warning line yellow; the rest of the line is plain. Nothing else is coloured:
agent output, stdout answers and `--json` never are. `NO_COLOR` (non-empty) and `TERM=dumb` turn it
off, and `CLICOLOR_FORCE` set to anything but `0` turns it on for a pipe. There is no flag.

**A signal death is an error.** An agent that dies from a signal while Pratfall was not interrupted
gets `status: "error"`, `error.code: "native_signal"` and exit `128 + N`. Every result carries
`native_signal`, the signal's name (`"SIGKILL"`) or `null`; when it is set, `native_exit_code` is
`null`, and `native_exit_code` is never negative. `interrupted` stays for a run that Pratfall itself
was interrupted in, and a workflow step that dies from a signal makes the workflow `error`.

**`output` never ends in CR or LF.** One rule, applied once where the result is built, for every
agent. The exception is `-x`/`--extract`, which keeps the extracted block's exact body, final line
break included, so a file written from it stays a POSIX text file.

**An agent's own error result is the error, not the answer.** When the agent marks its result as an
error (Claude's `is_error: true` and the like), its text becomes the error message in the closing
line and in `error.message`; stdout is empty and JSON `output` is `""`, the documented failure
shape. Partial answers on a failure still go to stdout.

**OS errors in plain words.** A user-facing `OSError` prints its lowercased `strerror` with the path
once, as in `cannot read config: permission denied`, never the Python repr, in config, trust,
prompt files, the editor and attachments.

## Rejected alternatives

- **Print the repeated stderr on real lines in the closing line.** The user still sees it twice.
- **Leave the two closing lines.** It contradicts the flow where stderr shows the agent's own
  diagnostics once plus one Pratfall line.
- **`native_exit_code: 128 + N` with no new key.** An agent that exited 137 and one killed by
  SIGKILL would look the same, the distinction a real exit code keeps.
- **Keep Python's negative return code in `native_exit_code`.** It is an internal convention of one
  language, not a documented value.
- **Colour whole lines, or add `--color auto|always|never`.** A coloured line is noisy, and
  `NO_COLOR` and `CLICOLOR_FORCE` already cover the cases a flag would.
- **Trim trailing line breaks per adapter.** Text adapters trimmed and structured ones passed them
  through; a per-adapter rule drifts again with the next adapter.

## Consequences

- A script tells a crash from a cancel by `status`, and reads the signal by name from
  `native_signal`; the 1.5.0 upgrade guide records the change.
- The text closing line and `error.message` differ on purpose: the line names the status, the
  duration and any provider message, while `error.message` also carries the agent's stderr.
- A failing agent's answer text never reaches stdout as if it were a result.
- A synthesized step result, such as a spawn failure, carries neither native field, as before.
- Each reworded message got an upgrade line, and a new message follows the same git-style form as
  the others.
