"""Post-bootstrap I/O for the original non-TTY capture, with separate status and input."""

import json
import os
import re
import selectors
from collections import deque
from collections.abc import Callable
from threading import get_ident
from typing import BinaryIO

from jeff.application.execution.pty_frames import PtyFrameFault, decode_pty_frame
from jeff.application.execution.pty_session import PtyRequest
from jeff.application.execution.pty_terminal import TerminalEnd, TerminalOutput
from jeff.infrastructure.runtime_output import _sensitive

from .pty_attach_io import InteractiveCapture, _Pipe, _pipe, _ready

_LINE = re.compile(
    rb"(?:pty fixture ready|bye|rows=[0-9]{1,2} columns=[0-9]{2,3}|echo: [ -~]{0,128})\n"
)
_MAX_LINE = 256
_MAX_OUTPUT = 16384
_IDLE_POLL_SECONDS = 0.025


class CapturedTerminalLane:
    """No ownership discovery, cancellation frames, or success inferred from guest status."""

    def __init__(
        self,
        capture: InteractiveCapture,
        *,
        clock_ms: Callable[[], int],
        cancel_owned: Callable[[PtyRequest, int], TerminalEnd],
        confirm_exit: Callable[[int, int], TerminalEnd],
    ) -> None:
        self._capture = capture
        self._streams = self._streams_now()
        self._pipes = self._snapshot()
        if len({(pipe.dev, pipe.inode) for pipe in self._pipes}) != 3:
            raise PtyFrameFault("PTY streams must be disjoint.")
        self._worker = get_ident()
        self._clock, self._cancel_owned, self._confirm_exit = clock_ms, cancel_owned, confirm_exit
        self._last = -1
        self._closed: set[int] = set()
        self._lines = {1: bytearray(), 2: bytearray()}
        self._events: deque[TerminalOutput] = deque()
        self._status: int | None = None
        self._ready_seen = False
        self._total = 0
        self._sealed = False

    def _streams_now(self) -> tuple[BinaryIO, BinaryIO, BinaryIO]:
        writer, output, status = self._capture.stdin, self._capture.stdout, self._capture.stderr
        if writer is None or output is None or status is None:
            raise PtyFrameFault("PTY capture is incomplete.")
        return writer, output, status

    def _snapshot(self) -> tuple[_Pipe, ...]:
        return tuple(
            _pipe(stream, mode=mode)
            for stream, mode in zip(
                self._streams, (os.O_WRONLY, os.O_RDONLY, os.O_RDONLY), strict=True
            )
        )

    def _remaining(self, deadline: int) -> float:
        now = self._clock()
        if get_ident() != self._worker or self._sealed or not self._last <= now < deadline:
            raise PtyFrameFault("PTY lane is unavailable.")
        self._last = now
        if (
            any(a is not b for a, b in zip(self._streams_now(), self._streams, strict=True))
            or self._snapshot() != self._pipes
        ):
            raise PtyFrameFault("PTY attachment changed.")
        return (deadline - now) / 1000

    def send_frame(self, frame: bytes, *, deadline_ms: int) -> int:
        decode_pty_frame(frame)  # Reject non-frame data and cancellation on this lane.
        fd = self._pipes[0].fd
        try:
            if not _ready(fd, selectors.EVENT_WRITE, self._remaining(deadline_ms)):
                raise PtyFrameFault("PTY input timed out.")
            self._remaining(deadline_ms)
            written = os.write(fd, frame)
            self._remaining(deadline_ms)
            if written != len(frame):
                raise PtyFrameFault("PTY input is unconfirmed; do not replay.")
            return written
        except Exception:
            self._sealed = True
            raise

    def cancel(self, request: PtyRequest, *, deadline_ms: int) -> TerminalEnd:
        self._remaining(deadline_ms)
        self._sealed = True
        return self._cancel_owned(request, deadline_ms)

    def _feed(self, channel: int, data: bytes) -> None:
        line = self._lines[channel]
        if channel == 1:
            self._total += len(data)
            if self._total > _MAX_OUTPUT:
                raise PtyFrameFault("PTY output limit exceeded.")
        for byte in data:
            line.append(byte)
            if len(line) > _MAX_LINE:
                raise PtyFrameFault("PTY line limit exceeded.")
            if byte != 10:
                continue
            if channel == 1:
                if _LINE.fullmatch(line) is None or _sensitive(line):
                    raise PtyFrameFault("PTY output refused.")
                self._ready_seen |= line == b"pty fixture ready\n"
                self._events.append(TerminalOutput(line.decode("ascii")))
            else:
                status = json.loads(line)
                if (
                    self._status is not None
                    or not isinstance(status, dict)
                    or set(status) != {"kind", "outcome", "exit_code"}
                    or status["kind"] != "candidate_end"
                    or status["outcome"] != "exited"
                    or type(status["exit_code"]) is not int
                    or not 0 <= status["exit_code"] <= 255
                ):
                    raise PtyFrameFault("PTY terminal status unconfirmed.")
                self._status = status["exit_code"]
            line.clear()

    def receive(self, *, deadline_ms: int) -> TerminalOutput | TerminalEnd | None:
        try:
            self._remaining(deadline_ms)
            while not self._events and self._closed != {1, 2}:
                if not self._read_once(deadline_ms):
                    return None
            if self._events:
                return self._events.popleft()
            if self._closed == {1, 2}:
                if self._status is None or any(self._lines.values()):
                    raise PtyFrameFault("PTY attachment ended without a complete terminal status.")
                self._sealed = True
                return self._confirm_exit(self._status, deadline_ms)
            return None
        except Exception:
            self._sealed = True
            return TerminalEnd("unknown")

    def _read_once(self, deadline_ms: int) -> bool:
        with selectors.DefaultSelector() as poll:
            for channel in (1, 2):
                if channel not in self._closed:
                    poll.register(self._pipes[channel].fd, selectors.EVENT_READ, channel)
            remaining = self._remaining(deadline_ms)
            if self._ready_seen:
                remaining = min(remaining, _IDLE_POLL_SECONDS)
            events = poll.select(remaining)
            for key, _ in events:
                self._remaining(deadline_ms)
                try:
                    data = os.read(key.fd, 1024)
                except BlockingIOError:
                    continue
                if data:
                    self._feed(key.data, data)
                else:
                    self._closed.add(key.data)
                    if self._lines[key.data]:
                        raise PtyFrameFault("PTY lane ended mid-line.")
            return bool(events)
