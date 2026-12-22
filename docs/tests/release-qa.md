# Release QA

Procedures a release repeats by hand, with the 1.5.0 results to compare against. The repository's
own gates (`just check`, `just coverage`, `just check-dist`) are described in
[release and distribution](../release.md); none of the passes below replaces them. Every pass here
spends no inference credits except the real-agent smoke.

- [Stub-agent pass](#stub-agent-pass)
- [Linux container pass](#linux-container-pass)
- [Real-agent smoke](#real-agent-smoke)

## Stub-agent pass

Exercises the built wheel as a user would, from an empty home, with fake agents on `PATH`. For
1.5.0 it ran a day before the release on macOS (arm64) with Python 3.13, on a wheel built from the
pre-release `main`, which still carried the 1.4.0 version number, before the fixes below.

**Setup.**

- Build the wheel (`just build`), install it with `pip install --no-index` into a fresh virtual
  environment, `SCRATCH/venv`, and run that environment's `prat` for every scenario.
- Run each scenario as `env -i HOME=SCRATCH/home PATH=SCRATCH/stubs:/usr/bin:/bin TERM=dumb
  SCRATCH/venv/bin/prat … </dev/null`, capturing stdout and stderr separately, since `prat` is not
  on that `PATH`. Confirm with `command -v` that each agent
  name resolves to the stub directory.
- The stub directory holds one executable per agent name (Claude, Codex, Gemini, Pi, OpenCode,
  Droid and Cursor were covered), each exec'ing one fake agent script with its own name. The script
  prints that agent's native output format: result JSON for Claude, Cursor and Droid, JSONL for
  Codex and Pi, a `response` JSON object for Gemini, JSONL plus a `--version` probe for OpenCode.
- Directives in the prompt drive the stub's behaviour: `SLEEP:N`, `PARTIALSLEEP:N` (a partial
  answer, then sleep), `EXIT:N`, `STDERR`, `IGNORETERM`, `CHILD:N` (a grandchild holding stdout),
  `BIG:N`, `STDERRBIG:N`, `BADJSON`, `LIST:N`, `JSONLIST:N`, `EMPTYOUT`, `ECHOALL`, `FAILITEM:X`,
  `NOTLOGGED` and `TOUCH:PATH`.
- The global config defined about two dozen profiles over seven agents (with `extends` chains), four
  templates and six workflows: a 30-item fan-out at `max_parallel = 8`, a broken workflow, two with
  5,000 items (`overflow` error and `truncate`), a nine-step graph mixing fan-out, `each`, `bind`
  and joins, and a slow one. Extra files passed with `--config` held the fan-out timing, signal and
  open-file cases. A project `.pratfile` held two profiles, a `review` that replaces the global
  one, and a workflow.
- Signals came from a small driver that starts `prat` in its own process group, sends the signal
  after a delay, records the exit code and the time to exit, and lists any stub, `prat __step` or
  grandchild process still alive afterwards.

**Scenario groups.** Each scenario has an ID, the command, the expected result and the observed
one.

| Group | Scenarios | Covers |
| --- | --- | --- |
| I | 16 | clean install into an empty home: install, bare `prat`, help, doctor, config, completion, version |
| F1 | 12 | first adoption: first runs, typos, local starter config, profile help, `-x` extraction, `-e` editing |
| F2 | 15 | scripts and pipes: stdin and context input, `--json`, native exit codes, timeouts, providers |
| F3 | 13 | a shared `.pratfile`: trust, replacement of global profiles, config labels, pinned workflows |
| F4 | 15 | recovery: config typos, signals (SIGINT, SIGTERM, SIGHUP, `nohup`), missing executables |
| F5 | 25 | workflows at scale: fan-outs, the nine-step graph, 5,000 items, failures, signals, parameters |
| A | 52 | adversarial input: bad flags, oversized or invalid agent output, odd files and terminals |

**1.5.0 result: 148 scenarios.** 139 passed, 7 failed, 1 was blocked and 1 was not run. The 7
failures covered 6 distinct findings. The blocked scenario was the fish completion syntax check,
since fish was not installed on that machine (CI installs it). The scenario not run was the
completion notification written to the terminal, which needs a terminal run past `notify_after`.
Exit codes, signal handling (130, 143 and 129 with no leftover processes), the stdout/stderr
contract and the large workflows all held. The 1.5.0 stub script, configs and scenario list were
not kept. A later pass rebuilds them from the setup and groups above, then compares group by group,
and against the findings below, rather than by the exact total: each group's behaviour should still
hold, and every finding should stay fixed.

**Findings that became fixes in 1.5.0.** One was a documentation correction; the rest changed
behaviour or wording, and the [upgrade guide](../user/upgrading.md) lists the reworded messages.

- A failed fan-out item stops new launches only; running items and steps finish. The review's
  draft of the user scenarios had said running items stop; the code and the workflow guide already
  did the former.
- A profile chain that fails to resolve now prints the replacement warning first when a local
  `.pratfile` replaced a profile in that chain, instead of only the bare resolution error.
- An unreadable or non-UTF-8 config no longer prints Python's `[Errno …]` text: it reads `cannot
  read config: permission denied` or `config is not valid UTF-8 (byte 0xff at offset N)`, with the
  path once. The same plain reasons apply to trust, prompt files, the editor and attachments.
- `-e` without a controlling terminal says that editing needs a terminal.
- Invalid agent JSON or JSONL names the decoder's reason in lowercase with its line and column; the
  `after 141ms` closing detail stays separate.
- A typo of a management command (`doctr`) now suggests it (`did you mean 'doctor'?`), and one
  adjacent transposition (`xc` for `cx`, `zhs` for `zsh`) is matched too.
- When an agent marks its own result as an error (Claude's `is_error`), that text is the error
  message and stdout is empty, instead of the text printing as the answer.
- A negative value for a flag that cannot take one goes straight to the range error; a second `--`
  reads `a second -- is not accepted`; a missing `--cwd`, `--add-dir` or `trust` path reads `does
  not exist`; the workflow step message reads `step 'scan' has no prompt and received no input`.
- A last polish round fixed `native_args = ["--"]` wording, kept the path in messages that name
  none, dropped the dangling `at` from JSON reasons, and showed OpenClaw's error text once.

## Linux container pass

Checks what a macOS run cannot: the Linux argument limit, and the suite on Linux. 1.5.0 used the
`python:3.13-slim` image on aarch64, run under Colima.

**Repeat it.** These steps reconstruct the pass from its record; they are not the literal
commands 1.5.0 ran.

1. Start the container runtime (for example `colima start`), then a container from the image with
   the checkout mounted read-only, so nothing in it touches the host's `.venv` or files:
   `docker run --rm -it -v "$PWD":/src:ro python:3.13-slim bash`.
2. In the container, install the tools as root:
   `apt-get update && apt-get install -y --no-install-recommends git ruby && pip install uv
   rust-just`. The formula test needs `ruby` and skips without it.
3. Create a non-root user and give it its own copy of the checkout, without the host's virtual
   environment: `useradd -m qa && cp -a /src /home/qa/pratfall && rm -rf /home/qa/pratfall/.venv
   && chown -R qa: /home/qa/pratfall`. Several tests check file modes and ownership, which root
   bypasses, so they skip under root; a root run is not a substitute for the non-root one.
4. Run the suite as that user: `su qa -c 'cd ~/pratfall && just test'`.
5. Run the installed QA as the same user: `su qa -c 'cd ~/pratfall && just check-dist'`. It builds
   both archives, installs them offline and runs the
   [installed-command harness](../../scripts/qa_installed.py). Read the whole report,
   `.cache/release/qa-installed.json` in the copy, before leaving the container, since the copy is
   removed with it.

**1.5.0 results to compare.**

- Suite: on the pre-release tree, a root run failed six tests: five permission tests that only
  fail because root ignores modes and ownership, and the Homebrew formula test, which needs `ruby`.
  All five permission tests passed as a non-root user. In 1.5.0 nine tests, those five among
  them, skip when the effective user is root, and the formula test skips when `ruby` is missing,
  each with a reason.
- Installed QA, wheel and sdist: 66 passed and 2 not run, exit 0.
- Argument limit: before the fix, a 127 KiB prompt to an agent that takes the prompt as an argument
  (Gemini, with a stub) reached the agent, while 129, 200 and 900 KiB prompts failed at exec with
  `Argument list too long`, blamed on the executable. Linux limits one argument to 128 KiB,
  its terminating NUL included. In 1.5.0 the limit is 131,071 bytes less the flag that shares the
  prompt's argument, checked before launch and printed exactly: for Gemini, a prompt of 131,062
  bytes is accepted and one of 131,063 is refused with exit 2 and `the limit is 131062 bytes (Gemini
  takes the prompt as an argument; Linux limits one argument to 128 KiB)`. Kiro, whose prompt is a
  bare argument, allows 131,071. A whole command line over the system limit reports `the command
  line for 'gemini' is too long for the system (E2BIG)`, exit 1. The per-agent limits are listed
  under the [argument-prompt agents](../user/agents.md#agents-that-take-the-prompt-as-an-argument).
  To repeat the boundary, install the wheel, put a stub `gemini` on `PATH`, and send prompt files
  of 131,062 and 131,063 bytes with `-f`; `--dry-run` shows the `max_prompt` line without a launch.

## Real-agent smoke

Real agents run in the user's own terminal, never in automated checks, with the cheapest model each
agent offers and a one-line prompt. The procedure, per-agent results, versions and blocked cases
are recorded in [native agent verification](../reference/live-verification.md); add the next
release's rows there rather than here.
