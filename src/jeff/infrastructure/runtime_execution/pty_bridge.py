"""Worker-local dispatch from validated frames to an already-owned guest PTY."""

import fcntl
import os
import stat
import sys
import termios
from collections.abc import Callable
from struct import Struct
from threading import get_ident
from typing import Literal, Protocol
from uuid import UUID

from jeff.application.execution.pty_frames import PtyFrameFault, accept_pty_frame
from jeff.application.execution.pty_session import (
    PtyCancel,
    PtyInput,
    PtyRequest,
    PtyResize,
    PtySession,
)


class OwnedGuestPty(Protocol):
    """Live controller capability, not an FD or ID supplied by a terminal client.

    Implementations must use the captured guest PTY master. Writes are one
    nonblocking attempt; resize may affect only that master. No launch or exec.
    """

    @property
    def binding(self) -> tuple[UUID, UUID, UUID]:
        """Return owner instance, job, and session for the original live master."""
        ...

    def write_input(self, payload: bytes) -> int: ...

    def resize(self, rows: int, columns: int) -> None: ...


_PTY_NUMBER = Struct("=I")
_TIOCGPTN = 0x80045430  # Linux ARM64/AMD64 asm-generic: _IOR('T', 0x30, unsigned int).


def _linux_master_index(fd: int) -> int:
    if sys.platform != "linux":
        raise OSError("The guest PTY master adapter requires Linux.")
    result = fcntl.ioctl(fd, _TIOCGPTN, bytes(_PTY_NUMBER.size))
    return _PTY_NUMBER.unpack(result)[0]


class GuestPtyMaster:
    """Own a duplicate of the controller's live, nonblocking Linux PTY master.

    Construction is internal to the owning worker. It does not allocate a PTY,
    accept a wire-supplied descriptor, or change the original fd's flags.
    """

    def __init__(self, captured_fd: int, binding: tuple[UUID, UUID, UUID]) -> None:
        if type(captured_fd) is not int or captured_fd < 3:
            raise OSError("A captured guest PTY master is required.")
        self._worker = get_ident()
        self._binding = binding
        fd = os.dup(captured_fd)
        try:
            self._identity = self._inspect(fd)
        except BaseException:
            os.close(fd)
            raise
        self._fd: int | None = fd

    @staticmethod
    def _inspect(fd: int, *, require_nonblocking: bool = True) -> tuple[int, ...]:
        info = os.fstat(fd)
        if not stat.S_ISCHR(info.st_mode) or (require_nonblocking and os.get_blocking(fd)):
            raise OSError("Guest PTY master must be a nonblocking character device.")
        return info.st_dev, info.st_ino, info.st_rdev, _linux_master_index(fd)

    def _require_worker(self) -> None:
        if get_ident() != self._worker:
            raise OSError("Guest PTY master requires its original worker.")

    def _checked_fd(self) -> int:
        self._require_worker()
        fd = self._fd
        if fd is None or self._inspect(fd) != self._identity:
            raise OSError("Guest PTY master is closed or changed.")
        return fd

    @property
    def binding(self) -> tuple[UUID, UUID, UUID]:
        self._checked_fd()
        return self._binding

    def readable_fd(self) -> int:
        """Borrow the original worker's checked master for a bounded output read."""
        return self._checked_fd()

    def write_input(self, payload: bytes) -> int:
        checked = PtyInput(data=payload)
        return os.write(self._checked_fd(), checked.data)

    def resize(self, rows: int, columns: int) -> None:
        size = PtyResize(rows=rows, columns=columns)
        termios.tcsetwinsize(self._checked_fd(), (size.rows, size.columns))

    def close(self) -> None:
        self._require_worker()
        if self._fd is not None:
            fd = self._fd
            self._fd = None
            # Don't close a numeric fd that no longer identifies our master.
            if self._inspect(fd, require_nonblocking=False) != self._identity:
                raise OSError("Guest PTY master changed before close.")
            os.close(fd)


class GuestPtyBridge:
    """One owning worker, one admitted session, and no transport fallback."""

    def __init__(
        self, session: PtySession, pty: OwnedGuestPty, *, clock_ms: Callable[[], int]
    ) -> None:
        if session.stage != "active" or pty.binding != (
            session.owner_instance_id,
            session.job_id,
            session.session_id,
        ):
            raise PtyFrameFault("Guest PTY does not match an active session.")
        self._session, self._pty, self._clock_ms = session, pty, clock_ms
        self._worker = get_ident()

    @property
    def session(self) -> PtySession:
        return self._session

    def _require_worker(self) -> None:
        if get_ident() != self._worker:
            raise PtyFrameFault("Guest PTY requires its original worker.")

    def dispatch(self, frame: bytes) -> Literal["accepted", "unknown"]:
        """Consume the sequence before the effect; never replay a partial write."""
        self._require_worker()
        now_ms = self._clock_ms()
        session, request = accept_pty_frame(self._session, frame, now_ms=now_ms)
        self._session = session
        try:
            if self._pty.binding != (session.owner_instance_id, session.job_id, session.session_id):
                raise OSError("Guest PTY binding changed.")
            action = request.action
            if isinstance(action, PtyInput):
                count = self._pty.write_input(action.data)
                if type(count) is not int or count != len(action.data):
                    raise OSError("Guest PTY write is unconfirmed.")
            elif isinstance(action, PtyResize):
                self._pty.resize(action.rows, action.columns)
            else:
                raise OSError("Cancellation cannot be dispatched to the PTY master.")
        except Exception:
            self._session = session.finish("unknown", now_ms=now_ms)
            return "unknown"
        return "accepted"

    def begin_cancel(self, request: PtyRequest) -> None:
        """Seal writes while the owned job controller handles cancellation."""
        self._require_worker()
        if not isinstance(request.action, PtyCancel):
            raise PtyFrameFault("Expected a separate job cancellation request.")
        self._session = self._session.accept(request, now_ms=self._clock_ms())

    def seal_unknown(self) -> None:
        """Seal a failed pump even if its current clock is no longer trustworthy."""
        self._require_worker()
        if self._session.stage in ("active", "stopping"):
            last = self._session.observed_at_ms
            assert last is not None
            self._session = self._session.finish("unknown", now_ms=last)

    def finish(
        self, outcome: Literal["exited", "cancelled", "unknown"], *, exit_code: int | None = None
    ) -> None:
        self._require_worker()
        self._session = self._session.finish(outcome, now_ms=self._clock_ms(), exit_code=exit_code)
