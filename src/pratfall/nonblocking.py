import errno
import os
import select
import time

POST_RUN_WAIT = 1.0
TRUNCATION_NOTE_WAIT = 0.25
TRUNCATION_NOTE = b"prat: stderr output truncated; the reader did not keep up\n"


def write_nonblocking(
    descriptor: int, data: bytes | bytearray, deadline: float | None = None
) -> int:
    offset = 0
    while offset < len(data):
        try:
            if not _writable(descriptor, deadline):
                return offset
            written = os.write(descriptor, data[offset : offset + select.PIPE_BUF])
        except BlockingIOError:
            return offset
        except OSError as error:
            if error.errno in {errno.EAGAIN, errno.EWOULDBLOCK}:
                return offset
            raise
        if written == 0:
            raise OSError(errno.EIO, "stderr write returned zero bytes")
        offset += written
    return offset


def _writable(descriptor: int, deadline: float | None) -> bool:
    wait = 0.0 if deadline is None else max(0.0, deadline - time.monotonic())
    poller = select.poll()
    try:
        poller.register(descriptor, select.POLLOUT)
        return bool(poller.poll(wait * 1000))
    except ValueError as error:
        raise OSError(errno.EBADF, str(error)) from error
