"""Exercise captured Unix pipes, without Docker, guest execution or a daemon."""

import os
import time
from contextlib import ExitStack
from types import SimpleNamespace
from uuid import uuid4

import pytest

from jeff.application.execution.pty_frames import encode_pty_frame
from jeff.application.execution.pty_session import PtyCancel, PtyInput, PtyRequest
from jeff.application.execution.pty_terminal import TerminalEnd, TerminalOutput
from jeff.infrastructure.runtime_execution.pty_terminal_io import CapturedTerminalLane


@pytest.fixture
def pipes():
    with ExitStack() as stack:

        def pair():
            reader, writer = os.pipe()
            for fd in (reader, writer):
                os.set_blocking(fd, False)
            return (
                stack.enter_context(os.fdopen(reader, "rb", buffering=0)),
                stack.enter_context(os.fdopen(writer, "wb", buffering=0)),
            )

        guest_input, control = pair()
        output, guest_output = pair()
        status, guest_status = pair()
        yield (
            SimpleNamespace(stdin=control, stdout=output, stderr=status),
            guest_input,
            guest_output,
            guest_status,
        )


def clock():
    return time.monotonic_ns() // 1000000


def test_input_goes_to_original_pipe_but_cancel_uses_owned_path(pipes):
    capture, guest_input, _, _ = pipes
    stopped = []
    lane = CapturedTerminalLane(
        capture,
        clock_ms=clock,
        confirm_exit=lambda *_: pytest.fail("unexpected exit"),
        cancel_owned=lambda request, end: (
            stopped.append((request, end)) or TerminalEnd("cancelled")
        ),
    )
    deadline = clock() + 500
    session = uuid4()
    frame = encode_pty_frame(
        PtyRequest(session_id=session, sequence=1, action=PtyInput(data=b"hello\n"))
    )
    assert lane.send_frame(frame, deadline_ms=deadline) == len(frame)
    assert guest_input.read(1024) == frame
    cancel = PtyRequest(session_id=session, sequence=2, action=PtyCancel())
    assert lane.cancel(cancel, deadline_ms=deadline) == TerminalEnd("cancelled")
    assert stopped == [(cancel, deadline)]
    assert guest_input.read(1024) is None


@pytest.mark.parametrize(
    "payload, status, expected",
    [
        (
            b"pty fixture ready\n",
            b'{"kind":"candidate_end","outcome":"exited","exit_code":0}\n',
            True,
        ),
        (b"echo: token=synthetic\n", b"", False),
        (
            b"pty fixture ready\n",
            b'{"kind":"candidate_end","outcome":"unknown","exit_code":125}\n',
            False,
        ),
    ],
)
def test_only_safe_output_and_confirmed_exit_are_returned(pipes, payload, status, expected):
    capture, _, guest_output, guest_status = pipes
    confirmed = []
    lane = CapturedTerminalLane(
        capture,
        clock_ms=clock,
        cancel_owned=lambda *_: pytest.fail("unexpected stop"),
        confirm_exit=lambda code, end: confirmed.append((code, end)) or TerminalEnd("exited", code),
    )
    deadline = clock() + 500
    guest_output.write(payload)
    if expected:
        assert lane.receive(deadline_ms=deadline) == TerminalOutput("pty fixture ready\n")
    guest_status.write(status)
    guest_output.close()
    guest_status.close()
    outcome = lane.receive(deadline_ms=deadline)
    assert outcome == (TerminalEnd("exited", 0) if expected else TerminalEnd("unknown"))
    assert confirmed == ([(0, deadline)] if expected else [])
