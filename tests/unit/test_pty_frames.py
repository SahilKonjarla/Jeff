"""Wire-shape and admitted-session checks without a terminal or runtime."""

from uuid import uuid4

import pytest

from jeff.application.execution.pty_frames import (
    MAX_PTY_FRAME_BYTES,
    PtyFrameFault,
    accept_pty_frame,
    decode_pty_frame,
    encode_pty_frame,
)
from jeff.application.execution.pty_session import PtyCancel, PtyInput, PtyRequest, PtyResize

from test_pty_session import _admit, _pending, _request


@pytest.mark.parametrize("action", [PtyInput(data=b"x" * 128), PtyResize(rows=80, columns=240)])
def test_round_trip_only_input_or_resize(action: PtyInput | PtyResize) -> None:
    session = _admit(_pending())
    request = _request(session, action)
    encoded = encode_pty_frame(request)
    assert len(encoded) <= MAX_PTY_FRAME_BYTES
    assert decode_pty_frame(encoded) == request


@pytest.mark.parametrize(
    "fault", ["magic", "kind", "short", "trailing", "control", "size", "sequence"]
)
def test_malformed_frames_do_not_decode(fault: str) -> None:
    request = _request(_pending(), PtyInput(data=b"x"))
    frame = encode_pty_frame(request)
    invalid = {
        "magic": b"JFG2" + frame[4:],
        "kind": frame[:4] + b"\xff" + frame[5:],
        "short": frame[:-1],
        "trailing": frame + b"x",
        "control": frame[:-1] + b"\x1b",
        "size": frame[:4] + b"\x02" + frame[5:],
        "sequence": frame[:21] + b"\0" * 4 + frame[25:],
    }
    with pytest.raises(PtyFrameFault):
        decode_pty_frame(invalid[fault])


def test_only_an_admitted_matching_session_accepts_the_next_frame() -> None:
    pending = _pending()
    request = _request(pending, PtyInput(data=b"x\n"))
    frame = encode_pty_frame(request)
    active = _admit(pending)
    for state in (pending, active.finish("exited", now_ms=100, exit_code=0)):
        with pytest.raises(PtyFrameFault, match="refused"):
            accept_pty_frame(state, frame, now_ms=101)
    alien = PtyRequest(session_id=uuid4(), sequence=1, action=request.action)
    with pytest.raises(PtyFrameFault, match="refused"):
        accept_pty_frame(active, encode_pty_frame(alien), now_ms=101)
    state, decoded = accept_pty_frame(active, frame, now_ms=101)
    assert decoded == request and state.sequence == 1 and state.input_used == 2
    with pytest.raises(PtyFrameFault, match="do not replay"):
        accept_pty_frame(state, frame, now_ms=102)
    with pytest.raises(PtyFrameFault, match="Cancellation"):
        encode_pty_frame(_request(state, PtyCancel()))
