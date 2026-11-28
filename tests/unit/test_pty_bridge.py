"""Replay and uncertainty checks against an in-memory PTY capability."""

from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

import pytest

from jeff.application.execution.pty_frames import PtyFrameFault, encode_pty_frame
from jeff.application.execution.pty_session import PtyCancel, PtyInput, PtyResize, PtySession
from jeff.infrastructure.runtime_execution.pty_bridge import GuestPtyBridge

from test_pty_session import _admit, _pending, _request


class FakeMaster:
    def __init__(self, session: PtySession, fault: str | None = None) -> None:
        self.binding: tuple[UUID, UUID, UUID] = (
            session.owner_instance_id, session.job_id, session.session_id,
        )
        self.calls: list[bytes | tuple[int, int]] = []
        self.fault = fault

    def write_input(self, payload: bytes) -> int:
        self.calls.append(payload)
        if self.fault == "write_error":
            raise OSError("synthetic unconfirmed write")
        return len(payload) - (1 if self.fault == "partial" else 0)

    def resize(self, rows: int, columns: int) -> None:
        self.calls.append((rows, columns))
        if self.fault == "resize_error":
            raise OSError("synthetic unconfirmed resize")


def test_bridge_only_passes_payload_and_dimensions_to_original_master() -> None:
    pending = _pending()
    master = FakeMaster(pending)
    with pytest.raises(PtyFrameFault, match="active session"):
        GuestPtyBridge(pending, master, clock_ms=lambda: 101)
    session = _admit(pending)
    bridge = GuestPtyBridge(session, master, clock_ms=lambda: 101)
    first = encode_pty_frame(_request(session, PtyInput(data=b"x\n")))
    with ThreadPoolExecutor(max_workers=1) as pool:
        with pytest.raises(PtyFrameFault, match="original worker"):
            pool.submit(bridge.dispatch, first).result(timeout=2)
    assert not master.calls
    assert bridge.dispatch(first) == "accepted"
    with pytest.raises(PtyFrameFault, match="do not replay"):
        bridge.dispatch(first)
    resize = encode_pty_frame(_request(bridge.session, PtyResize(rows=40, columns=120)))
    assert bridge.dispatch(resize) == "accepted"
    assert master.calls == [b"x\n", (40, 120)]
    bridge.begin_cancel(_request(bridge.session, PtyCancel()))
    assert bridge.session.stage == "stopping"
    with pytest.raises(PtyFrameFault, match="refused"):
        bridge.dispatch(first)
    bridge.finish("cancelled")
    assert bridge.session.stage == "cancelled" and master.calls == [b"x\n", (40, 120)]


@pytest.mark.parametrize("fault", ["partial", "write_error", "resize_error", "binding"])
def test_unconfirmed_effect_is_terminal_and_never_replayed(fault: str) -> None:
    session = _admit(_pending())
    master = FakeMaster(session, fault)
    bridge = GuestPtyBridge(session, master, clock_ms=lambda: 101)
    action = PtyResize(rows=40, columns=120) if fault == "resize_error" else PtyInput(data=b"x\n")
    frame = encode_pty_frame(_request(session, action))
    if fault == "binding":
        master.binding = session.owner_instance_id, uuid4(), session.session_id
    assert bridge.dispatch(frame) == "unknown"
    assert bridge.session.stage == "unknown" and bridge.session.sequence == 1
    calls = master.calls.copy()
    assert len(calls) == (0 if fault == "binding" else 1)
    with pytest.raises(PtyFrameFault, match="do not replay"):
        bridge.dispatch(frame)
    assert master.calls == calls
