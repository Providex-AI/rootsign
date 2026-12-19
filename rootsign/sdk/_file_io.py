"""Complete an append before its caller acknowledges durable evidence."""

from __future__ import annotations

import errno
import os


def write_all(fd: int, data: bytes) -> None:
    """Write every byte, or raise; a short OS write is not a complete record.

    Callers own the descriptor, serialization, fsync policy and writer lock.
    Partial data is left in place if a later write fails: deleting evidence
    or claiming it was accepted would conceal the failed append.
    """
    remaining = memoryview(data)
    while remaining:
        written = os.write(fd, remaining)
        if written <= 0:
            raise OSError(errno.EIO, "write made no progress")
        remaining = remaining[written:]
