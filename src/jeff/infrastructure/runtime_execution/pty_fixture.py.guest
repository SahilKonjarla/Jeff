"""One synthetic interactive program for Slice 5; never executes commands."""

import os
import sys
from collections.abc import Callable
from typing import BinaryIO

_MAX_LINE = 128


def interact(
    source: BinaryIO, sink: BinaryIO, terminal_size: Callable[[], os.terminal_size]
) -> int:
    def emit(data: bytes) -> None:
        sink.write(data + b"\n")
        sink.flush()

    emit(b"pty fixture ready")
    while True:
        raw = source.readline(_MAX_LINE + 2)
        if not raw:
            return 0
        line = raw.removesuffix(b"\n")
        if len(line) > _MAX_LINE or any(byte < 32 or byte > 126 for byte in line):
            emit(b"invalid fixture input")
            return 2
        if line == b"quit":
            emit(b"bye")
            return 0
        if line == b"size":
            try:
                size = terminal_size()
            except OSError:
                emit(b"terminal size unavailable")
                return 2
            if not 2 <= size.lines <= 80 or not 10 <= size.columns <= 240:
                emit(b"terminal size out of bounds")
                return 2
            emit(f"rows={size.lines} columns={size.columns}".encode("ascii"))
        else:
            emit(b"echo: " + line)


def main() -> int:
    return interact(sys.stdin.buffer, sys.stdout.buffer, lambda: os.get_terminal_size(0))


if __name__ == "__main__":
    raise SystemExit(main())
