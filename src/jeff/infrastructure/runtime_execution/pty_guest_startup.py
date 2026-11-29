"""Prototype Python guest startup composition, not the packaged ARM64 entry.

Kept as feasibility code. The deployed guest starts the pinned Linux child
artifact and uses the fixed bootstrap exchange on the original capture.
"""

from collections.abc import Callable
from threading import get_ident
from typing import Protocol
from uuid import UUID

from jeff.application.execution.pty_frames import PtyFrameFault
from jeff.application.execution.pty_session import PtySession

from .pty_admission import AuthenticatedPtyHandoff, OneShotPtyAdmission, PtyApprovalEnvelope
from .pty_allocation import allocate_guest_pty
from .pty_bridge import GuestPtyBridge
from .pty_guest_io import GuestDescriptorIO, admit_guest_session
from .pty_parent import ChildEnd, OwnedCancel, ParentResult, run_pty_parent


class GuestStartupIO(Protocol):
    """Guard-side effects only, bound to the original admitted attempt."""

    @property
    def frame_fd(self) -> int:
        """Captured interactive frame pipe; never the authorization channel."""
        ...

    def receive_handoff(self, *, deadline_ms: int) -> AuthenticatedPtyHandoff:
        """Receive one bounded authenticated message from the private controller."""
        ...

    def launch_fixture(self, slave_fd: int, session: PtySession, *, deadline_ms: int) -> None:
        """Launch only the fixed fixture with the qualified child handoff and policy."""
        ...

    def lifecycle(self) -> ChildEnd | OwnedCancel | None: ...

    def publish(self, text: str, deadline_ms: int) -> None: ...

    def request_owned_stop(self) -> None:
        """Request bounded cleanup only for the original child, if ownership is confirmed."""
        ...


class GuestStartup:
    """One owning worker consumes one startup attempt, even on refusal."""

    def __init__(
        self,
        pending: PtySession,
        review: PtyApprovalEnvelope,
        *,
        expected_claim_id: UUID,
        guest_challenge: str,
        key: bytes,
        startup_deadline_ms: int,
        clock_ms: Callable[[], int],
        io: GuestStartupIO,
    ) -> None:
        self._worker = get_ident()
        self._attempt: Callable[[], ParentResult] | None = lambda: _run_interactive_guest(
            pending,
            review,
            expected_claim_id=expected_claim_id,
            guest_challenge=guest_challenge,
            key=key,
            startup_deadline_ms=startup_deadline_ms,
            clock_ms=clock_ms,
            io=io,
        )

    def run(self) -> ParentResult:
        if get_ident() != self._worker:
            raise PtyFrameFault("Interactive startup requires its original guest worker.")
        attempt, self._attempt = self._attempt, None
        if attempt is None:
            raise PtyFrameFault("Interactive startup attempt already consumed; do not replay.")
        return attempt()


def _run_interactive_guest(
    pending: PtySession,
    review: PtyApprovalEnvelope,
    *,
    expected_claim_id: UUID,
    guest_challenge: str,
    key: bytes,
    startup_deadline_ms: int,
    clock_ms: Callable[[], int],
    io: GuestStartupIO,
) -> ParentResult:
    """Authenticate before allocating; refuse early, and never replay a launch."""
    if pending.stage != "pending" or type(key) is not bytes or len(key) != 32:
        raise PtyFrameFault("Interactive guest startup is not eligible for admission.")
    before = clock_ms()
    if (
        type(before) is not int
        or type(startup_deadline_ms) is not int
        or not 0 <= before < startup_deadline_ms
    ):
        raise PtyFrameFault("Interactive guest admission deadline is unavailable.")
    message = io.receive_handoff(deadline_ms=startup_deadline_ms)
    verifier = OneShotPtyAdmission.authenticate(
        review,
        expected_claim_id=expected_claim_id,
        guest_challenge=guest_challenge,
        message=message,
        key=key,
    )
    admitted_at = clock_ms()
    if type(admitted_at) is not int or not before <= admitted_at < startup_deadline_ms:
        raise PtyFrameFault("Interactive guest admission expired or its clock regressed.")
    admitted = admit_guest_session(pending, verifier, now_ms=admitted_at)
    launch_deadline = min(startup_deadline_ms, admitted_at + admitted.grant.lifetime_ms)
    launch_attempted = False
    stop_requested = False
    result: ParentResult | None = None
    bridge: GuestPtyBridge | None = None

    def stop_once() -> None:
        nonlocal stop_requested
        if not stop_requested:
            stop_requested = True
            io.request_owned_stop()

    try:
        with allocate_guest_pty(admitted) as pair:
            bridge = GuestPtyBridge(admitted, pair.master, clock_ms=clock_ms)
            source = GuestDescriptorIO(
                admitted,
                io.frame_fd,
                pair.master,
                clock_ms=clock_ms,
                lifecycle=io.lifecycle,
                publish=io.publish,
                stop=stop_once,
            )
            now = clock_ms()
            if type(now) is not int or not admitted_at <= now < launch_deadline:
                raise PtyFrameFault("Interactive guest launch deadline elapsed.")
            launch_attempted = True
            io.launch_fixture(pair.slave_fd, admitted, deadline_ms=launch_deadline)
            pair.close_slave()
            result = run_pty_parent(bridge, source, clock_ms=clock_ms)
        assert result is not None
        return result
    except Exception:
        if not launch_attempted:
            raise PtyFrameFault("Interactive guest setup failed before launch.") from None
        if bridge is not None:
            bridge.seal_unknown()
        if result is None or result.outcome == "unknown":
            try:
                stop_once()
            except Exception:
                pass
        return ParentResult("unknown", stop_requested=stop_requested)
