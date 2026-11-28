"""Drive the interactive parent with fake events, without device or process I/O."""

from collections import deque
from collections.abc import Iterable

import pytest

from jeff.application.execution.pty_frames import encode_pty_frame
from jeff.application.execution.pty_session import PtyCancel, PtyInput, PtyRequest, PtyResize
from jeff.infrastructure.runtime_execution.pty_bridge import GuestPtyBridge
from jeff.infrastructure.runtime_execution.pty_parent import (
    ChildEnd,
    InputFrame,
    MasterOutput,
    OwnedCancel,
    ParentResult,
    run_pty_parent,
)

from test_pty_bridge import FakeMaster
from test_pty_session import _admit, _pending, _request

Event = InputFrame | MasterOutput | OwnedCancel | ChildEnd


class FakeIO:
    def __init__(self, events: Iterable[Event], *, lose_stop: bool = False) -> None:
        self.events = deque(events)
        self.output: list[str] = []
        self.stops = 0
        self.lose_stop = lose_stop

    def next_event(self, *, deadline_ms: int) -> Event | None:
        assert deadline_ms == 1100
        return self.events.popleft() if self.events else None

    def publish_output(self, text: str, *, deadline_ms: int) -> None:
        assert deadline_ms == 1100
        self.output.append(text)

    def request_owned_stop(self) -> None:
        self.stops += 1
        if self.lose_stop:
            raise OSError("synthetic stop acknowledgement loss")


def test_parent_routes_frames_and_complete_output_then_reports_exit() -> None:
    session = _admit(_pending())
    master = FakeMaster(session)
    bridge = GuestPtyBridge(session, master, clock_ms=lambda: 101)
    source = FakeIO([
        InputFrame(encode_pty_frame(_request(session, PtyInput(data=b"x\n")))),
        MasterOutput(b"echo: x"), MasterOutput(b"\n"),
        InputFrame(encode_pty_frame(PtyRequest(
            session_id=session.session_id, sequence=2, action=PtyResize(rows=40, columns=120),
        ))),
        ChildEnd("exited", exit_code=7),
    ])
    assert run_pty_parent(bridge, source, clock_ms=lambda: 101) == ParentResult("exited", 7)
    assert source.output == ["echo: x\n"] and source.stops == 0
    assert master.calls == [b"x\n", (40, 120)] and bridge.session.stage == "exited"


@pytest.mark.parametrize("lose_stop", [False, True])
def test_parent_cancel_requires_confirmed_end_and_does_not_retry(lose_stop: bool) -> None:
    session = _admit(_pending())
    master = FakeMaster(session)
    bridge = GuestPtyBridge(session, master, clock_ms=lambda: 101)
    source = FakeIO([OwnedCancel(_request(session, PtyCancel())), ChildEnd("cancelled")], lose_stop=lose_stop)
    result = run_pty_parent(bridge, source, clock_ms=lambda: 101)
    assert result == ParentResult("unknown" if lose_stop else "cancelled", stop_requested=True)
    assert bridge.session.stage == result.outcome and not master.calls and source.stops == 1


@pytest.mark.parametrize("fault", [
    "partial", "malformed", "escape", "sensitive", "output_limit", "deadline", "clock", "eof", "unconfirmed_exit",
])
def test_parent_seals_unknown_io_before_any_replay(fault: str) -> None:
    session = _admit(_pending())
    master = FakeMaster(session, "partial" if fault == "partial" else None)
    now = {"deadline": 1100, "clock": 99}.get(fault, 101)
    bridge = GuestPtyBridge(session, master, clock_ms=lambda: now)
    frame = encode_pty_frame(_request(session, PtyInput(data=b"x\n")))
    unsafe: dict[str, list[Event]] = {
        "partial": [InputFrame(frame), InputFrame(frame)],
        "malformed": [InputFrame(b"invalid"), InputFrame(frame)],
        "escape": [MasterOutput(b"\x1b[2J\n")],
        "sensitive": [MasterOutput(b"pass"), MasterOutput(b"word=synthetic\n")],
        "output_limit": [MasterOutput(b"a\n" * 512)] * 17,
        "deadline": [InputFrame(frame)],
        "clock": [InputFrame(frame)],
        "eof": [],
        "unconfirmed_exit": [ChildEnd("unknown")],
    }
    source = FakeIO(unsafe[fault])
    assert run_pty_parent(bridge, source, clock_ms=lambda: now) == ParentResult("unknown", stop_requested=True)
    assert bridge.session.stage == "unknown" and source.stops == 1
    assert master.calls == ([b"x\n"] if fault == "partial" else [])
    if fault == "output_limit":
        assert sum(map(len, source.output)) == 16384
    else:
        assert not source.output
