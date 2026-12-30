import errno
import fcntl
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

from pratfall.models import NormalizedResult

RUN_LOG_VARIABLE = "PRATFALL_RUN_LOG"
RUN_LOG_SCHEMA_VERSION = 1
LOCK_WAIT = 2.0
_LOCK_POLL = 0.01


def run_record(
    result: NormalizedResult, started_at: datetime, finished_at: datetime
) -> dict[str, object]:
    return {
        "schema_version": RUN_LOG_SCHEMA_VERSION,
        "started_at": _utc(started_at),
        "finished_at": _utc(finished_at),
        "agent": result.agent,
        "profile": result.profile,
        "model": result.model,
        "reported_models": list(result.reported_models or ()),
        "native_session_id": result.native_session_id,
        "status": result.status,
        "exit_code": result.exit_code,
        "native_exit_code": result.native_exit_code,
        "native_signal": result.native_signal,
        "error_code": None if result.error is None else result.error.code,
        "duration_ms": result.duration_ms,
    }


def _utc(moment: datetime) -> str:
    text = moment.astimezone(UTC).isoformat(timespec="milliseconds")
    return text.replace("+00:00", "Z")


def append_record(path: Path, record: dict[str, object], *, lock_wait: float = LOCK_WAIT) -> None:
    line = (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8")
    for directory in reversed([parent for parent in path.parents if not parent.exists()]):
        directory.mkdir(mode=0o700, exist_ok=True)
    # O_NONBLOCK keeps a FIFO without a reader from blocking the open.
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NONBLOCK, 0o600)
    try:
        _lock(descriptor, lock_wait)
        size = os.fstat(descriptor).st_size
        if os.write(descriptor, line) != len(line):
            os.ftruncate(descriptor, size)
            raise OSError(errno.EIO, "incomplete write")
    finally:
        os.close(descriptor)


def _lock(descriptor: int, wait: float) -> None:
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            if time.monotonic() >= deadline:
                raise OSError(errno.EAGAIN, "timed out waiting for the file lock") from error
            time.sleep(_LOCK_POLL)
        else:
            return
