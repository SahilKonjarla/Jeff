"""One-shot controller bootstrap I/O on an original non-TTY capture."""

import fcntl
import os
import selectors
import stat
from collections.abc import Callable
from dataclasses import dataclass
from threading import get_ident
from typing import BinaryIO, Protocol

from jeff.application.execution.pty_frames import PtyFrameFault

from .pty_bootstrap import _CHALLENGE, _HANDOFF, _HANDOFF_MAGIC


class InteractiveCapture(Protocol):
    """Borrow the actual live attachment's original stream objects."""

    @property
    def stdin(self) -> BinaryIO | None: ...

    @property
    def stdout(self) -> BinaryIO | None: ...

    @property
    def stderr(self) -> BinaryIO | None: ...


@dataclass(frozen=True)
class _Pipe:
    fd: int
    dev: int
    inode: int


def _pipe(stream: BinaryIO, *, mode: int) -> _Pipe:
    fd = stream.fileno()
    if fd < 3:
        raise PtyFrameFault("Interactive attachment overlaps controller standard streams.")
    info = os.fstat(fd)
    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    if not stat.S_ISFIFO(info.st_mode) or flags & os.O_ACCMODE != mode or not flags & os.O_NONBLOCK:
        raise PtyFrameFault("Interactive attachment requires captured nonblocking pipes.")
    return _Pipe(fd, info.st_dev, info.st_ino)


def _ready(fd: int, event: int, timeout: float) -> bool:
    with selectors.DefaultSelector() as selector:
        selector.register(fd, event)
        return bool(selector.select(timeout))


class CapturedPtyBootstrapIO:
    """One verified attachment, no shell, no workload output reads or cleanup.

    The caller must hold the original capture and revalidate the pinned
    interactive guard through `require_verified`. This adapter never starts,
    closes or signals a process and does not accept client-supplied descriptors.
    """

    def __init__(
        self,
        capture: InteractiveCapture,
        *,
        clock_ms: Callable[[], int],
        require_verified: Callable[[InteractiveCapture, int], None],
    ) -> None:
        control, workload, guard = capture.stdin, capture.stdout, capture.stderr
        if control is None or workload is None or guard is None:
            raise PtyFrameFault("Interactive attachment is missing a captured stream.")
        self._capture = capture
        self._control, self._workload, self._guard = control, workload, guard
        self._clock_ms, self._require_verified = clock_ms, require_verified
        self._worker = get_ident()
        self._challenge_left = _CHALLENGE.size
        self._sealed = False
        self._last_ms = -1
        try:
            self._identity = self._snapshot()
        except (OSError, ValueError):
            raise PtyFrameFault("Interactive attachment stream identity is unconfirmed.") from None

    def _snapshot(self) -> tuple[_Pipe, _Pipe, _Pipe]:
        capture = self._capture
        if (
            capture.stdin is not self._control
            or capture.stdout is not self._workload
            or capture.stderr is not self._guard
        ):
            raise PtyFrameFault("Interactive attachment stream changed.")
        pipes = (
            _pipe(self._control, mode=os.O_WRONLY),
            _pipe(self._workload, mode=os.O_RDONLY),
            _pipe(self._guard, mode=os.O_RDONLY),
        )
        if (
            len({pipe.fd for pipe in pipes}) != 3
            or len({(pipe.dev, pipe.inode) for pipe in pipes}) != 3
        ):
            raise PtyFrameFault("Interactive attachment streams are not disjoint.")
        return pipes

    def _remaining(self, deadline_ms: int) -> float:
        now = self._clock_ms()
        if (
            type(now) is not int
            or type(deadline_ms) is not int
            or not max(0, self._last_ms) <= now < deadline_ms
        ):
            raise PtyFrameFault("Interactive attachment deadline elapsed or clock regressed.")
        self._last_ms = now
        return (deadline_ms - now) / 1000

    def _verified(self, deadline_ms: int) -> float:
        self._remaining(deadline_ms)
        self._require_verified(self._capture, deadline_ms)
        if self._snapshot() != self._identity:
            raise PtyFrameFault("Interactive attachment descriptor identity changed.")
        return self._remaining(deadline_ms)

    def _require_worker(self) -> None:
        if get_ident() != self._worker or self._sealed:
            raise PtyFrameFault("Interactive bootstrap capture is unavailable; do not replay.")

    def read(self, limit: int, *, deadline_ms: int) -> bytes:
        self._require_worker()
        try:
            if type(limit) is not int or not 1 <= limit <= self._challenge_left:
                raise PtyFrameFault("Invalid bounded challenge read.")
            fd = self._identity[2].fd
            if not _ready(fd, selectors.EVENT_READ, self._verified(deadline_ms)):
                raise PtyFrameFault("Interactive guard challenge timed out.")
            self._verified(deadline_ms)
            data = os.read(fd, limit)
            self._verified(deadline_ms)
            if not 0 < len(data) <= limit:
                raise PtyFrameFault("Interactive guard challenge was truncated.")
            self._challenge_left -= len(data)
            return data
        except Exception:
            self._sealed = True
            raise PtyFrameFault(
                "Interactive guard challenge is unconfirmed; do not replay."
            ) from None

    def write(self, data: bytes, *, deadline_ms: int) -> int:
        self._require_worker()
        self._sealed = True  # No later writes even if delivery is uncertain.
        try:
            if (
                self._challenge_left
                or type(data) is not bytes
                or len(data) != _HANDOFF.size
                or not data.startswith(_HANDOFF_MAGIC)
            ):
                raise PtyFrameFault("Invalid private handoff frame.")
            fd = self._identity[0].fd
            if not _ready(fd, selectors.EVENT_WRITE, self._verified(deadline_ms)):
                raise PtyFrameFault("Interactive handoff write timed out.")
            self._verified(deadline_ms)
            written = os.write(fd, data)
            self._verified(deadline_ms)
            if written != len(data):
                raise PtyFrameFault("Interactive handoff write was partial.")
            return written
        except Exception:
            raise PtyFrameFault(
                "Interactive handoff write is unconfirmed; do not replay."
            ) from None
