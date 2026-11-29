"""Private terminal session policy on the original worker, below authenticated IPC."""

from collections.abc import Callable
from threading import get_ident
from typing import Literal, Protocol

from jeff.application.execution.pty_frames import encode_pty_frame
from jeff.application.execution.pty_session import (
    NativeTerminalGrant,
    PtyCancel,
    PtyRequest,
    PtySession,
)
from jeff.application.execution.pty_terminal import TerminalEnd, TerminalOutput

_UNKNOWN = TerminalEnd("unknown")


class OwnedTerminalLane(Protocol):
    """Only the original verified capture may back this port."""

    def send_frame(self, frame: bytes, *, deadline_ms: int) -> int: ...

    def receive(self, *, deadline_ms: int) -> TerminalOutput | TerminalEnd | None:
        """Return sanitized output or a separately verified durable terminal outcome."""
        ...

    def cancel(self, request: PtyRequest, *, deadline_ms: int) -> TerminalEnd: ...


class PtyWorkerSession:
    """A typed, single-worker session; never create, adopt, or retry a container."""

    def __init__(
        self, session: PtySession, lane: OwnedTerminalLane, *, clock_ms: Callable[[], int]
    ) -> None:
        if session.stage != "active" or session.admitted_at_ms is None:
            raise ValueError("PTY requires an already-admitted session.")
        self._session, self._lane, self._clock = session, lane, clock_ms
        self._worker = get_ident()
        self._end: TerminalEnd | None = None
        self._ready = False
        self._initial_output: TerminalOutput | None = None
        self._output_bytes = 0

    @classmethod
    def open(
        cls,
        session: PtySession,
        lane: OwnedTerminalLane,
        *,
        clock_ms: Callable[[], int],
        deadline_ms: int,
    ) -> "PtyWorkerSession":
        """Wait for the original guest's ready event before exposing the client port."""
        worker = cls(session, lane, clock_ms=clock_ms)
        ready = worker.receive(deadline_ms=deadline_ms)
        if not isinstance(ready, TerminalOutput) or not worker._ready:
            raise ValueError("PTY readiness not confirmed; do not replay launch.")
        worker._initial_output = ready
        return worker

    @property
    def session(self) -> PtySession:
        return self._session

    def _remaining(self, deadline_ms: int) -> int:
        now = self._clock()
        observed = self._session.observed_at_ms
        if type(now) is not int or observed is None or not observed <= now < deadline_ms:
            raise ValueError("PTY request deadline or clock unconfirmed.")
        return now

    def submit(self, request: PtyRequest, *, deadline_ms: int) -> Literal["accepted", "unknown"]:
        if get_ident() != self._worker or self._end is not None:
            return "unknown"
        try:
            now = self._remaining(deadline_ms)
            cancel = isinstance(request.action, PtyCancel)
            if not self._ready and not cancel:
                return "unknown"
            self._session = self._session.accept(request, now_ms=now)
            if cancel:
                observation = self._lane.cancel(request, deadline_ms=deadline_ms)
                self._accept_end(observation, self._remaining(deadline_ms))
                return "accepted" if self._end == TerminalEnd("cancelled") else "unknown"
            frame = encode_pty_frame(request)
            if self._lane.send_frame(frame, deadline_ms=deadline_ms) != len(frame):
                raise ValueError("PTY request delivery unconfirmed.")
            self._remaining(deadline_ms)
            return "accepted"
        except Exception:
            self._end = _UNKNOWN
            return "unknown"

    def _accept_end(self, event: TerminalEnd, now: int) -> None:
        if event.outcome != "unknown":
            self._session = self._session.finish(
                event.outcome, now_ms=now, exit_code=event.exit_code
            )
        self._end = event if event.outcome != "unknown" else _UNKNOWN

    def receive(self, *, deadline_ms: int) -> TerminalOutput | TerminalEnd | None:
        if get_ident() != self._worker:
            return _UNKNOWN
        if self._end is not None:
            return self._end
        try:
            self._remaining(deadline_ms)
            if self._initial_output is not None:
                initial, self._initial_output = self._initial_output, None
                return initial
            event = self._lane.receive(deadline_ms=deadline_ms)
            if event is None:
                return None
            now = self._remaining(deadline_ms)
            if isinstance(event, TerminalEnd):
                self._accept_end(event, now)
                return self._end
            if not isinstance(event, TerminalOutput):
                raise ValueError("Invalid PTY output event.")
            if not self._ready:
                ready = (
                    "native fixture ready\n"
                    if isinstance(self._session.grant, NativeTerminalGrant)
                    else "pty fixture ready\n"
                )
                if event.text != ready:
                    raise ValueError("PTY readiness not confirmed.")
                self._ready = True
            self._output_bytes += len(event.text)
            if self._output_bytes > 16384 or any(
                c != "\n" and not " " <= c <= "~" for c in event.text
            ):
                raise ValueError("Invalid PTY output.")
            return event
        except Exception:
            self._end = _UNKNOWN
            return self._end
