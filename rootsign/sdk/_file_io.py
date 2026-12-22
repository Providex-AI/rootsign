"""Complete an append before its caller acknowledges durable evidence."""

from __future__ import annotations

import errno
import os


def write_all(fd: int, data: bytes) -> None:
    """Append every byte, or leave the file as it was and raise.

    A short OS write is not a complete record, so the rest is written before
    returning. If that fails, the file is cut back to its length before the
    append: a partial line is not evidence a verifier can check, and the next
    record would be appended onto it, making an honest session read TAMPERED.
    The loss stays visible, as an exception here and a sequence gap in the file.

    `fd` must be open for appending, with no other writer on the file: a
    concurrent append would be cut off with the partial one. Callers own the
    descriptor, serialization, fsync policy and writer lock.
    """
    size = os.fstat(fd).st_size
    remaining = memoryview(data)
    try:
        while remaining:
            written = os.write(fd, remaining)
            if written <= 0:
                raise OSError(errno.EIO, "write made no progress")
            remaining = remaining[written:]
    except BaseException as exc:
        try:
            os.ftruncate(fd, size)
        except OSError as rollback:
            # The write failure is what the caller must act on; keep it.
            exc.add_note(f"the partial record could not be removed: {rollback}")
        raise
