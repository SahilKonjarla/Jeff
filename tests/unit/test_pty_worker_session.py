"""One worker-owned terminal session, with no subprocess or IPC transport."""

from collections import deque

import pytest

from jeff.application.execution.pty_frames import encode_pty_frame
from jeff.application.execution.pty_session import PtyCancel, PtyInput, PtyRequest
from jeff.application.execution.pty_terminal import TerminalEnd, TerminalOutput
from jeff.infrastructure.runtime_execution.pty_worker_session import PtyWorkerSession

from test_pty_session import _admit, _pending

_READY = TerminalOutput("pty fixture ready\n")


class Lane:
    def __init__(self, *events, partial=False):
        self.events = deque(events)
        self.frames = []
        self.stops = []
        self.partial = partial

    def receive(self, *, deadline_ms):
        assert deadline_ms == 200
        return self.events.popleft()

    def send_frame(self, frame, *, deadline_ms):
        self.frames.append(frame)
        return len(frame) - int(self.partial)

    def cancel(self, request, *, deadline_ms):
        self.stops.append(request)
        return TerminalEnd("cancelled")


def test_ready_then_typed_input_and_owned_stop():
    session = _admit(_pending())
    lane = Lane(_READY)
    worker = PtyWorkerSession.open(session, lane, clock_ms=lambda: 101, deadline_ms=200)
    request = PtyRequest(session_id=session.session_id, sequence=1, action=PtyInput(data=b"ok\n"))
    assert worker.submit(request, deadline_ms=200) == "accepted"
    assert lane.frames == [encode_pty_frame(request)]
    assert worker.receive(deadline_ms=200) == _READY
    stop = PtyRequest(session_id=session.session_id, sequence=2, action=PtyCancel())
    assert worker.submit(stop, deadline_ms=200) == "accepted"
    assert worker.submit(stop, deadline_ms=200) == "unknown"
    assert worker.receive(deadline_ms=200) == TerminalEnd("cancelled")
    assert lane.stops == [stop] and len(lane.frames) == 1


@pytest.mark.parametrize("first", [None, TerminalOutput("unexpected\n"), TerminalEnd("unknown")])
def test_open_refuses_unconfirmed_ready(first):
    with pytest.raises(ValueError, match="readiness not confirmed"):
        PtyWorkerSession.open(
            _admit(_pending()), Lane(first), clock_ms=lambda: 101, deadline_ms=200
        )


def test_short_write_seals_session_without_replay():
    session = _admit(_pending())
    lane = Lane(_READY, partial=True)
    worker = PtyWorkerSession.open(session, lane, clock_ms=lambda: 101, deadline_ms=200)
    request = PtyRequest(session_id=session.session_id, sequence=1, action=PtyInput(data=b"ok\n"))
    assert worker.submit(request, deadline_ms=200) == "unknown"
    assert worker.submit(request, deadline_ms=200) == "unknown"
    assert worker.receive(deadline_ms=200) == TerminalEnd("unknown")
    assert len(lane.frames) == 1 and not lane.stops
