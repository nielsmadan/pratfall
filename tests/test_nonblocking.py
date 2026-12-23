import errno
import os
import resource
import select
import threading
import time

import pytest

from pratfall.nonblocking import write_nonblocking


def _nonblocking_pipe() -> tuple[int, int]:
    read_fd, write_fd = os.pipe()
    os.set_blocking(read_fd, False)
    os.set_blocking(write_fd, False)
    return read_fd, write_fd


def test_write_nonblocking_writes_empty_and_multi_chunk_payloads() -> None:
    read_fd, write_fd = _nonblocking_pipe()
    try:
        assert write_nonblocking(write_fd, b"") == 0
        payload = b"x" * (select.PIPE_BUF * 2 + 17)
        written = write_nonblocking(write_fd, payload)
        assert written == len(payload)
        assert os.read(read_fd, len(payload)) == payload
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_write_nonblocking_stops_at_partial_offset_when_pipe_fills() -> None:
    read_fd, write_fd = _nonblocking_pipe()
    try:
        chunk = b"a" * select.PIPE_BUF
        while write_nonblocking(write_fd, chunk) == len(chunk):
            pass
        assert write_nonblocking(write_fd, b"more") == 0
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_write_nonblocking_waits_for_reader_within_deadline() -> None:
    read_fd, write_fd = _nonblocking_pipe()
    try:
        chunk = b"b" * select.PIPE_BUF
        while write_nonblocking(write_fd, chunk) == len(chunk):
            pass

        def drain_soon() -> None:
            time.sleep(0.05)
            while True:
                try:
                    if not os.read(read_fd, 65536):
                        break
                except BlockingIOError:
                    break

        thread = threading.Thread(target=drain_soon)
        thread.start()
        try:
            written = write_nonblocking(write_fd, b"hello", deadline=time.monotonic() + 1.0)
        finally:
            thread.join()
        assert written == 5
    finally:
        os.close(read_fd)
        os.close(write_fd)


@pytest.mark.parametrize(
    "error",
    [
        BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"),
        OSError(errno.EWOULDBLOCK, "Resource temporarily unavailable"),
    ],
)
def test_write_nonblocking_returns_offset_on_blocking_write_errors(
    monkeypatch: pytest.MonkeyPatch, error: OSError
) -> None:
    read_fd, write_fd = _nonblocking_pipe()
    try:
        calls = 0

        def fail_second(fd: int, data: bytes) -> int:
            nonlocal calls
            calls += 1
            if calls == 1:
                return len(data)
            raise error

        monkeypatch.setattr(os, "write", fail_second)
        payload = b"z" * (select.PIPE_BUF + 10)
        assert write_nonblocking(write_fd, payload) == select.PIPE_BUF
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_write_nonblocking_raises_eio_on_zero_byte_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_fd, write_fd = _nonblocking_pipe()
    try:
        monkeypatch.setattr(os, "write", lambda _fd, _data: 0)
        with pytest.raises(OSError) as exc_info:
            write_nonblocking(write_fd, b"abc")
        assert exc_info.value.errno == errno.EIO
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_write_nonblocking_raises_ebadf_for_negative_or_closed_fd() -> None:
    with pytest.raises(OSError) as neg_exc:
        write_nonblocking(-1, b"abc")
    assert neg_exc.value.errno == errno.EBADF

    read_fd, write_fd = _nonblocking_pipe()
    os.close(read_fd)
    os.close(write_fd)
    with pytest.raises(OSError) as closed_exc:
        write_nonblocking(write_fd, b"abc")
    assert closed_exc.value.errno == errno.EBADF


def test_write_nonblocking_propagates_broken_pipe() -> None:
    read_fd, write_fd = _nonblocking_pipe()
    os.close(read_fd)
    try:
        with pytest.raises(BrokenPipeError):
            write_nonblocking(write_fd, b"abc")
    finally:
        os.close(write_fd)


def test_write_nonblocking_supports_descriptors_at_or_above_fd_setsize() -> None:
    soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft <= 1050:
        pytest.skip("RLIMIT_NOFILE too low to allocate fd >= FD_SETSIZE")
    read_fd, write_fd = _nonblocking_pipe()
    high_fd = -1
    try:
        for candidate in range(1050, min(soft, 1200)):
            try:
                os.fstat(candidate)
            except OSError:
                high_fd = os.dup2(write_fd, candidate)
                break
        if high_fd < 0:
            pytest.skip("no free fd >= 1050 available")
        os.set_blocking(high_fd, False)
        assert write_nonblocking(high_fd, b"high-fd") == 7
        assert os.read(read_fd, 7) == b"high-fd"
    finally:
        if high_fd >= 0:
            os.close(high_fd)
        os.close(read_fd)
        os.close(write_fd)
