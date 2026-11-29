"""Exercise the real dispatcher threads with a synthetic owned session."""

import asyncio
import threading
import time
from types import SimpleNamespace
from typing import Never, cast

import pytest
from test_pty_session import _pending

from jeff.application.dispatch import ProjectDispatcher
from jeff.application.execution.pty_terminal import TerminalOutput
from jeff.application.runtime import ControlFault
from jeff.infrastructure.runtime_dispatch import RuntimeDispatcher
from jeff.infrastructure.runtime_ipc.pty_session import PtySessionRequest
from jeff.infrastructure.runtime_pty_reservation import (
    OwnedPtyLifetime,
    PtyLaunchRefused,
    PtyReservation,
)


@pytest.mark.parametrize("confirmed", [True, False])
def test_reserved_dispatcher_worker_keeps_session_and_counts_shutdown(confirmed: bool) -> None:
    dispatcher = RuntimeDispatcher(cast(ProjectDispatcher, SimpleNamespace()))
    owner_thread = None
    closed = threading.Event()
    pending = _pending()

    def open_session(deadline: float) -> OwnedPtyLifetime:
        nonlocal owner_thread
        owner_thread = threading.get_ident()
        session = pending.admit(
            pending.grant.digest,
            owner=pending.owner_instance_id,
            job=pending.job_id,
            now_ms=time.monotonic_ns() // 1_000_000,
        )

        def receive(*, deadline_ms: int) -> TerminalOutput:
            assert threading.get_ident() == owner_thread
            return TerminalOutput("pty fixture ready\n")

        def close(*, deadline: float) -> bool:
            assert threading.get_ident() == owner_thread
            closed.set()
            return confirmed

        return cast(
            OwnedPtyLifetime,
            SimpleNamespace(
                attachment=SimpleNamespace(session=session, receive=receive), close=close
            ),
        )

    dispatcher.start()
    try:
        reservation = dispatcher.reserve_pty(open_session, deadline=time.monotonic() + 2)
        instance, job, session = reservation.ready.result(timeout=2)
        assert owner_thread != threading.get_ident()
        assert not dispatcher.actions_drained and dispatcher.live_pty is reservation
        with pytest.raises(ControlFault) as refused:
            dispatcher.reserve_pty(open_session, deadline=time.monotonic() + 2)
        assert refused.value.code == "runtime_busy"
        call = PtySessionRequest(
            operation="receive",
            expected_instance_id=instance,
            job_id=job,
            session_id=session,
            remaining_ms=300,
        )
        result = asyncio.run(reservation.exchange(call, deadline=time.monotonic() + 0.3))
        assert result.outcome == "output"
        dispatcher.begin_drain(time.monotonic() + 1)
        assert closed.wait(1)
    finally:
        dispatcher.close(timeout=2)
    assert dispatcher.actions_drained and dispatcher.live_pty is None
    assert dispatcher.shutdown_confirmed is confirmed


def test_positive_prelaunch_refusal_does_not_quarantine_dispatcher() -> None:
    def refuse(deadline: float) -> Never:
        raise PtyLaunchRefused

    reservation = PtyReservation(refuse, time.monotonic() + 1)
    assert reservation.run() is True
    with pytest.raises(PtyLaunchRefused):
        reservation.ready.result(timeout=1)
