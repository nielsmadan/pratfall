# Cursor

**Evidence recorded:** 2026-09-09, with accounting updates on 2026-09-10.
**Method:** Source inspection and native observations where explicitly described below.

**Baseline:** Published Cursor 2026.09.08 package.

## Native contract

JSON print mode succeeds with one `type: result`, `subtype: success`, `is_error: false` object and a
string `result`. The docs state that failures exit nonzero and need not emit well-formed JSON, so
native exit status takes precedence over decoder failure. Published package source confirms
Commander's end-of-options handling. Pratfall supplies global print/model options first, then the
explicit `agent` command, native arguments, and `--` before the prompt. The root command does not
enable positional options, so commander still parses global options after `agent`; command-like text such as `login` and flags such
as `--force` remain data. No token usage is documented, and the argv prompt inherits OS size limits.
Whole-document parsing is bounded and rejects duplicate keys, excessive numeric width/nesting,
nonfinite numbers and invalid Unicode anywhere in the document.

The 2026-10-13 output-documentation recheck confirms this envelope. Its `result` can aggregate
assistant commentary before tools and the later answer; Pratfall returns that native string without
attempting to isolate only the final prose. Current package delimiter parsing was not re-audited.

## Session id (verified 2026-09-19)

The documented single-JSON success object carries `session_id` beside `result` and
`duration_ms`. Pratfall reports it as `native_session_id` when it is a string and ignores any other
shape, matching how the rest of that envelope is read. Cursor accepts no requested session id.

## Workspace trust (observed 2026-12-20)

Headless Cursor refuses a directory it does not yet trust and exits with "Workspace Trust
Required". Pratfall adds no trust bypass. Pass native `--trust` after `--`
(`prat cursor PROMPT -- --trust`) or in `native_args`; a live run in a fresh directory was refused
without the flag and ran with it.

## Saved model (observed 2026-12-20)

A headless run with `--model` changed the default model Cursor saves in its `cli-config.json`,
from `claude-sonnet-5-5` to `auto-smart`, so later sessions open on the model that run chose.
This is why Pratfall warns on stderr whenever a Cursor run sets a model; see
[Cursor](../user/agents.md#cursor).

## Sources

- [Parameters](https://cursor.com/docs/cli/reference/parameters)
- [output format](https://cursor.com/docs/cli/reference/output-format)

## Implementation

- [Pratfall adapter](../../src/pratfall/adapters/cursor.py)
- [Shared execution boundary](../execution.md)
- [Interface comparison and evidence scope](overview.md)
