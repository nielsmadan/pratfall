import errno
import io
import os
import select
import signal
import threading
from pathlib import Path
from typing import Any, BinaryIO, cast

import pytest

from pratfall import prompt_input
from pratfall.errors import PratError
from pratfall.limits import ARGUMENT_PROMPT_LIMIT, DEFAULT_MAX_PROMPT
from pratfall.prompt_input import (
    InputInterrupted,
    PromptLimit,
    PromptSource,
    acquire_prompt,
    prompt_limit,
)


class UntouchableStdin:
    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"standard input was used: {name}")


def untouchable() -> BinaryIO:
    return cast(BinaryIO, UntouchableStdin())


@pytest.mark.parametrize("kind", ["inline", "file"])
def test_explicit_prompt_neither_reads_nor_inspects_stdin(tmp_path: Path, kind: str) -> None:
    (tmp_path / "prompt.md").write_bytes(b"times 5")
    source = (
        PromptSource("inline", "times 5") if kind == "inline" else PromptSource("file", "prompt.md")
    )
    assert acquire_prompt(source, tmp_path, untouchable()) == b"times 5"


@pytest.mark.parametrize("kind", ["terminal", "closed", "unavailable"])
def test_inline_prompt_works_without_redirected_stdin(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stream = io.BytesIO(b"terminal input")
    if kind == "terminal":
        monkeypatch.setattr(stream, "isatty", lambda: True)
    elif kind == "closed":
        stream.close()
    stdin_stream = None if kind == "unavailable" else stream
    assert acquire_prompt(PromptSource("inline", "prompt"), tmp_path, stdin_stream) == b"prompt"
    if kind == "terminal":
        assert stream.tell() == 0


def test_a_terminal_with_no_prompt_lists_every_prompt_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stream = io.BytesIO(b"")
    monkeypatch.setattr(stream, "isatty", lambda: True)
    with pytest.raises(PratError) as caught:
        acquire_prompt(None, tmp_path, stream)
    assert str(caught.value) == (
        "provide exactly one prompt as text, --prompt TEXT, --file PATH, "
        "or redirected standard input"
    )


def test_file_read_errors_lead_with_the_flag(tmp_path: Path) -> None:
    with pytest.raises(PratError) as missing:
        acquire_prompt(PromptSource("file", "nope.md", "-f"), tmp_path, None)
    assert str(missing.value) == (
        f"-f: cannot open prompt file {tmp_path / 'nope.md'}: no such file or directory"
    )
    with pytest.raises(PratError) as directory:
        prompt_input.prepend_contexts((".",), b"task", tmp_path)
    assert str(directory.value) == f"--context: context file is not a regular file: {tmp_path}"


def test_content_errors_name_the_file_that_holds_them(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("fine")
    (tmp_path / "b.bin").write_bytes(b"\xff")
    (tmp_path / "nul.md").write_bytes(b"a\0b")
    with pytest.raises(PratError) as encoding:
        prompt_input.prepend_contexts(("a.md", "b.bin"), b"task", tmp_path)
    assert str(encoding.value) == "--context: context file b.bin is not valid UTF-8"
    with pytest.raises(PratError) as nul:
        acquire_prompt(PromptSource("file", "nul.md"), tmp_path, None)
    assert str(nul.value) == "--file: prompt file nul.md must not contain NUL bytes"


STDIN_HEADER = b"# Context: stdin\n\n"


@pytest.mark.parametrize("stdin", [b"diff\n", "café\n雪\n".encode(), b" \n", b""])
def test_stdin_context_is_a_block_headed_stdin(tmp_path: Path, stdin: bytes) -> None:
    assert prompt_input.prepend_contexts(("-",), b"review", tmp_path, io.BytesIO(stdin)) == (
        STDIN_HEADER + stdin + b"\n\nreview"
    )


def test_stdin_context_keeps_argument_order(tmp_path: Path) -> None:
    (tmp_path / "a").write_bytes(b"one")
    stdin = io.BytesIO(b"piped")
    assert prompt_input.prepend_contexts(("a", "-", "a"), b"task", tmp_path, stdin) == (
        b'# Context: "a"\n\none\n\n' + STDIN_HEADER + b'piped\n\n# Context: "a"\n\none\n\ntask'
    )


@pytest.mark.parametrize(
    ("stdin", "message"),
    [
        (b"\xff", "standard input context is not valid UTF-8"),
        (b"x\0y", "NUL"),
        (b"x" * DEFAULT_MAX_PROMPT, "the limit is"),
    ],
)
def test_stdin_context_rejects_invalid_input(tmp_path: Path, stdin: bytes, message: str) -> None:
    with pytest.raises(PratError, match=message):
        prompt_input.prepend_contexts(("-",), b"task", tmp_path, io.BytesIO(stdin))


def test_stdin_context_without_stdin_is_an_input_error(tmp_path: Path) -> None:
    with pytest.raises(PratError) as raised:
        prompt_input.prepend_contexts(("-",), b"task", tmp_path, None)
    assert str(raised.value) == "cannot read standard input"


@pytest.mark.parametrize("excess", [0, 1])
def test_stdin_context_limit_includes_header_separator_and_task(
    tmp_path: Path, excess: int
) -> None:
    task = "é".encode()
    stdin = b"x" * (DEFAULT_MAX_PROMPT - len(STDIN_HEADER) - 2 - len(task) + excess)
    if excess:
        with pytest.raises(PratError, match="the limit is"):
            prompt_input.prepend_contexts(("-",), task, tmp_path, io.BytesIO(stdin))
    else:
        assert prompt_input.prepend_contexts(("-",), task, tmp_path, io.BytesIO(stdin)) == (
            STDIN_HEADER + stdin + b"\n\n" + task
        )


def test_named_file_is_opened_nonblocking_and_handlers_are_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_text("prompt", encoding="utf-8")
    opened: list[int] = []
    real_open = os.open

    def recording_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes], flags: int
    ) -> int:
        opened.append(flags)
        return real_open(path, flags)

    previous = {
        chosen: signal.getsignal(chosen)
        for chosen in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    }
    monkeypatch.setattr(os, "open", recording_open)
    assert acquire_prompt(PromptSource("file", str(prompt_file)), tmp_path, None) == b"prompt"
    assert opened == [os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)]
    assert {chosen: signal.getsignal(chosen) for chosen in previous} == previous


@pytest.mark.parametrize("chosen", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_signal_during_validation_interrupts_and_restores_handlers(
    chosen: signal.Signals, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous = {
        candidate: signal.getsignal(candidate)
        for candidate in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    }
    original_validate = prompt_input._validate

    def interrupting_validate(value: bytes, label: str, *, allow_empty: bool = False) -> bytes:
        os.kill(os.getpid(), chosen)
        return original_validate(value, label, allow_empty=allow_empty)

    monkeypatch.setattr(prompt_input, "_validate", interrupting_validate)
    with pytest.raises(
        InputInterrupted, match=rf"interrupted by {chosen.name} \(signal {chosen.value}\)"
    ) as raised:
        acquire_prompt(PromptSource("inline", "prompt"), tmp_path, None)

    assert raised.value.signum == chosen
    assert {candidate: signal.getsignal(candidate) for candidate in previous} == previous


@pytest.mark.parametrize("kind", ["terminal", "closed", "unavailable", "empty"])
def test_optional_base_accepts_absent_input(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stream = io.BytesIO(b"")
    if kind == "terminal":
        monkeypatch.setattr(stream, "isatty", lambda: True)
    elif kind == "closed":
        stream.close()
    stdin_stream = None if kind == "unavailable" else stream
    assert acquire_prompt(None, tmp_path, stdin_stream, allow_absent=True) == b""


@pytest.mark.parametrize(
    ("stdin", "message"),
    [
        (b" \n", "standard input is empty or whitespace-only"),
        (b"\xff", "standard input is not valid UTF-8"),
        (b"\0", "standard input must not contain NUL bytes"),
    ],
)
def test_optional_base_still_validates_provided_implicit_input(
    stdin: bytes, message: str, tmp_path: Path
) -> None:
    stdin_stream = io.BytesIO(stdin)
    with pytest.raises(PratError) as caught:
        acquire_prompt(None, tmp_path, stdin_stream, allow_absent=True)
    assert (str(caught.value), caught.value.code) == (message, "invalid_arguments")


def test_stdin_descriptor_is_read_across_chunks_and_retried_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_end, write_end = os.pipe()
    polled, first_read = threading.Event(), threading.Event()
    failures: list[OSError] = [BlockingIOError(), OSError(errno.EINTR, "Interrupted system call")]
    real_select, real_read = select.select, os.read

    def polling(*args: Any) -> Any:
        polled.set()
        return real_select(*args)

    def reading(descriptor: int, count: int) -> bytes:
        if failures:
            raise failures.pop(0)
        chunk = real_read(descriptor, count)
        first_read.set()
        return chunk

    def write() -> None:
        polled.wait(10)
        os.write(write_end, b"first ")
        first_read.wait(10)
        os.write(write_end, b"second")
        os.close(write_end)

    monkeypatch.setattr(select, "select", polling)
    monkeypatch.setattr(os, "read", reading)
    writer = threading.Thread(target=write)
    writer.start()
    with os.fdopen(read_end, "rb") as stdin:
        assert acquire_prompt(None, tmp_path, stdin) == b"first second"
    writer.join(10)
    assert failures == []


def test_stdin_descriptor_read_error_is_an_input_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_end, write_end = os.pipe()
    os.write(write_end, b"prompt")
    os.close(write_end)

    def failing(_descriptor: int, _count: int) -> bytes:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(os, "read", failing)
    with os.fdopen(read_end, "rb") as stdin, pytest.raises(PratError) as caught:
        acquire_prompt(None, tmp_path, stdin)
    assert (str(caught.value), caught.value.code) == (
        "cannot read standard input: input/output error",
        "invalid_arguments",
    )


@pytest.mark.parametrize("path", ['notes "one"\\two\n雪😀\x7f.md', "./-", "empty.md"])
def test_context_preserves_content_and_quotes_supplied_label(tmp_path: Path, path: str) -> None:
    content = b"" if path == "empty.md" else " \r\n$input 雪\r\n".encode()
    (tmp_path / path).write_bytes(content)
    expected_label = {
        'notes "one"\\two\n雪😀\x7f.md': b'"notes \\"one\\"\\\\two\\n\\u96ea\\ud83d\\ude00\\u007f.md"',
        "./-": b'"./-"',
        "empty.md": b'"empty.md"',
    }[path]
    assert prompt_input.prepend_contexts((path,), b"task", tmp_path) == (
        b"# Context: " + expected_label + b"\n\n" + content + b"\n\ntask"
    )


def test_context_order_duplicates_and_symlinks(tmp_path: Path) -> None:
    (tmp_path / "a").write_bytes(b"one")
    (tmp_path / "b").symlink_to(tmp_path / "a")
    assert prompt_input.prepend_contexts(("a", "b", "a"), b"task", tmp_path) == (
        b'# Context: "a"\n\none\n\n# Context: "b"\n\none\n\n# Context: "a"\n\none\n\ntask'
    )


@pytest.mark.parametrize("kind", ["context", "prompt"])
def test_file_parent_traversal_follows_directory_symlink(tmp_path: Path, kind: str) -> None:
    (tmp_path / "target" / "sub").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "target" / "sub", target_is_directory=True)
    (tmp_path / "notes.md").write_bytes(b"root notes")
    (tmp_path / "target" / "notes.md").write_bytes(b"target notes")
    path = "link/../notes.md"
    if kind == "context":
        assert prompt_input.prepend_contexts((path,), b"task", tmp_path) == (
            b'# Context: "link/../notes.md"\n\ntarget notes\n\ntask'
        )
    else:
        stdin_stream = io.BytesIO(b"")
        assert acquire_prompt(PromptSource("file", path), tmp_path, stdin_stream) == b"target notes"


@pytest.mark.parametrize("content", [b"\xff", b"a\0b"])
def test_context_rejects_invalid_content(tmp_path: Path, content: bytes) -> None:
    (tmp_path / "a").write_bytes(content)
    with pytest.raises(PratError, match=r"valid UTF-8|NUL"):
        prompt_input.prepend_contexts(("a",), b"task", tmp_path)


@pytest.mark.parametrize("kind", ["missing", "directory", "fifo"])
def test_context_requires_regular_file(tmp_path: Path, kind: str) -> None:
    path = tmp_path / kind
    if kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    with pytest.raises(PratError, match=r"cannot open context file|not a regular file"):
        prompt_input.prepend_contexts((kind,), b"task", tmp_path)


@pytest.mark.parametrize("excess", [0, 1])
def test_context_limit_includes_every_label_separator_and_task(tmp_path: Path, excess: int) -> None:
    (tmp_path / "a").write_bytes(b"first")
    prefix = b'# Context: "a"\n\nfirst\n\n# Context: "b"\n\n'
    task = "雪".encode()
    content = b"x" * (DEFAULT_MAX_PROMPT - len(prefix) - 2 - len(task) + excess)
    (tmp_path / "b").write_bytes(content)
    if excess:
        with pytest.raises(PratError, match="the limit is"):
            prompt_input.prepend_contexts(("a", "b"), task, tmp_path)
    else:
        assert prompt_input.prepend_contexts(("a", "b"), task, tmp_path) == (
            prefix + content + b"\n\n" + task
        )


def test_context_label_overflow_fails_before_opening_files(tmp_path: Path) -> None:
    with pytest.raises(PratError, match="the limit is"):
        prompt_input.prepend_contexts(
            ("missing", "also-missing"), b"x" * (DEFAULT_MAX_PROMPT - 30), tmp_path
        )


def test_oversized_context_file_fails_before_reading_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a").write_bytes(b"x" * DEFAULT_MAX_PROMPT)
    reads: list[int] = []
    original_read = os.read

    def record_read(descriptor: int, size: int) -> bytes:
        reads.append(size)
        return original_read(descriptor, size)

    monkeypatch.setattr(os, "read", record_read)
    with pytest.raises(PratError) as caught:
        prompt_input.prepend_contexts(("a", "missing"), b"x" * (DEFAULT_MAX_PROMPT - 50), tmp_path)
    assert str(caught.value) == (
        f"prompt is {2 * DEFAULT_MAX_PROMPT - 8} bytes; the limit is 4 MiB (built-in default); "
        "raise max_prompt to send more"
    )
    assert reads == []


def test_stdin_context_reads_only_remaining_budget(tmp_path: Path) -> None:
    stream = io.BytesIO(b"x" * DEFAULT_MAX_PROMPT)
    task = b"y" * (DEFAULT_MAX_PROMPT - len(STDIN_HEADER) - 2 - 1)
    with pytest.raises(PratError, match="the limit is"):
        prompt_input.prepend_contexts(("-",), task, tmp_path, stream)
    assert stream.tell() == 2


@pytest.mark.parametrize("chosen", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_context_signal_interrupts_read_and_restores_handlers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chosen: signal.Signals
) -> None:
    (tmp_path / "a").write_bytes(b"context")
    previous = {
        candidate: signal.getsignal(candidate)
        for candidate in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    }
    original_read = os.read

    def interrupting_read(descriptor: int, size: int) -> bytes:
        os.kill(os.getpid(), chosen)
        return original_read(descriptor, size)

    monkeypatch.setattr(os, "read", interrupting_read)
    with pytest.raises(InputInterrupted) as caught:
        prompt_input.prepend_contexts(("a",), b"task", tmp_path)
    assert caught.value.signum == chosen
    assert {candidate: signal.getsignal(candidate) for candidate in previous} == previous


@pytest.mark.parametrize("value", [b"", b" \n\t"])
@pytest.mark.parametrize("kind", ["stdin", "inline", "file"])
def test_edit_draft_allows_blank_sources(tmp_path: Path, value: bytes, kind: str) -> None:
    source: PromptSource
    stdin_stream = io.BytesIO(value if kind == "stdin" else b"")
    if kind == "stdin":
        source = PromptSource("stdin")
    elif kind == "file":
        (tmp_path / "draft.md").write_bytes(value)
        source = PromptSource("file", "draft.md")
    else:
        source = PromptSource("inline", value.decode())
    assert (
        acquire_prompt(source, tmp_path, stdin_stream, allow_absent=True, allow_blank=True) == value
    )


GEMINI = PromptLimit(ARGUMENT_PROMPT_LIMIT, "Gemini")
CONTEXT_A = b'# Context: "a"\n\n\n\n'


def test_oversized_prompt_file_reports_its_size_without_reading_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "big").write_bytes(b"x" * 1100001)
    reads: list[int] = []
    original_read = os.read

    def record_read(descriptor: int, size: int) -> bytes:
        reads.append(size)
        return original_read(descriptor, size)

    monkeypatch.setattr(os, "read", record_read)
    with pytest.raises(PratError) as caught:
        acquire_prompt(PromptSource("file", "big"), tmp_path, untouchable(), limit=GEMINI)
    assert str(caught.value) == (
        "prompt is 1100001 bytes; the limit is 1 MiB (Gemini takes the prompt as an argument)"
    )
    assert reads == []


@pytest.mark.parametrize(
    ("limit", "accepted"),
    [(GEMINI, False), (PromptLimit(DEFAULT_MAX_PROMPT), True)],
)
def test_prompt_file_limit_follows_the_agent(
    tmp_path: Path, limit: PromptLimit, accepted: bool
) -> None:
    (tmp_path / "big").write_bytes(b"x" * 1100001)
    source = PromptSource("file", "big")
    if accepted:
        assert len(acquire_prompt(source, tmp_path, None, limit=limit)) == 1100001
    else:
        with pytest.raises(PratError, match="Gemini takes the prompt as an argument"):
            acquire_prompt(source, tmp_path, None, limit=limit)


def test_oversized_stdin_reports_that_it_exceeds_the_limit() -> None:
    stream = io.BytesIO(b"x" * (ARGUMENT_PROMPT_LIMIT + 10))
    with pytest.raises(PratError) as caught:
        acquire_prompt(None, Path(), stream, limit=GEMINI)
    assert str(caught.value) == (
        "prompt is more than 1048576 bytes; the limit is 1 MiB "
        "(Gemini takes the prompt as an argument)"
    )
    assert stream.tell() == ARGUMENT_PROMPT_LIMIT + 1


@pytest.mark.parametrize("excess", [0, 1])
def test_inline_prompt_is_checked_against_the_agent_limit(tmp_path: Path, excess: int) -> None:
    text = "x" * (ARGUMENT_PROMPT_LIMIT + excess)
    if not excess:
        assert len(acquire_prompt(PromptSource("inline", text), tmp_path, None, limit=GEMINI)) == (
            ARGUMENT_PROMPT_LIMIT
        )
        return
    with pytest.raises(PratError) as caught:
        acquire_prompt(PromptSource("inline", text), tmp_path, None, limit=GEMINI)
    assert str(caught.value) == (
        "prompt is 1048577 bytes; the limit is 1 MiB (Gemini takes the prompt as an argument)"
    )


@pytest.mark.parametrize(
    ("platform", "prefix", "agent", "size", "limit_text"),
    [
        (
            "linux",
            "--prompt=",
            "Gemini",
            131062,
            (
                "131062 bytes (Gemini takes the prompt as an argument; "
                "Linux limits one argument to 128 KiB)"
            ),
        ),
        (
            "linux",
            "",
            "Kiro",
            131071,
            (
                "131071 bytes (Kiro takes the prompt as an argument; "
                "Linux limits one argument to 128 KiB)"
            ),
        ),
        (
            "darwin",
            "--prompt=",
            "Gemini",
            1048576,
            "1 MiB (Gemini takes the prompt as an argument)",
        ),
        ("darwin", "", "Kiro", 1048576, "1 MiB (Kiro takes the prompt as an argument)"),
    ],
)
def test_argument_limit_follows_the_platform_and_the_prompt_flag(
    tmp_path: Path, platform: str, prefix: str, agent: str, size: int, limit_text: str
) -> None:
    limit = prompt_limit(
        DEFAULT_MAX_PROMPT, "argument", prefix, agent, "built-in default", platform
    )
    accepted = PromptSource("inline", "x" * size)
    assert len(acquire_prompt(accepted, tmp_path, None, limit=limit)) == size
    with pytest.raises(PratError) as caught:
        acquire_prompt(PromptSource("inline", "x" * (size + 1)), tmp_path, None, limit=limit)
    assert caught.value.exit_code == 2
    assert str(caught.value) == f"prompt is {size + 1} bytes; the limit is {limit_text}"


def test_a_stdin_agent_keeps_max_prompt_on_linux() -> None:
    limit = prompt_limit(DEFAULT_MAX_PROMPT, "stdin", "", "Codex", "built-in default", "linux")
    assert limit == PromptLimit(DEFAULT_MAX_PROMPT, origin="built-in default")


def test_context_limit_follows_the_agent(tmp_path: Path) -> None:
    (tmp_path / "a").write_bytes(b"x" * ARGUMENT_PROMPT_LIMIT)
    with pytest.raises(PratError) as caught:
        prompt_input.prepend_contexts(("a",), b"task", tmp_path, limit=GEMINI)
    assert str(caught.value) == (
        f"prompt is {ARGUMENT_PROMPT_LIMIT + len(CONTEXT_A) + len(b'task')} bytes; the limit is 1 MiB "
        "(Gemini takes the prompt as an argument)"
    )


def test_inline_prompt_rejects_lone_surrogate(tmp_path: Path) -> None:
    with pytest.raises(PratError) as caught:
        acquire_prompt(PromptSource("inline", "\ud800"), tmp_path, io.BytesIO(b""))
    assert (str(caught.value), caught.value.code) == (
        "prompt is not valid UTF-8",
        "invalid_arguments",
    )
