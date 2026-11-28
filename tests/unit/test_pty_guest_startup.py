"""Exercise the startup sequence with an authenticated handoff and fake guest I/O."""

from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest

from jeff.application.execution.pty_frames import PtyFrameFault, encode_pty_frame
from jeff.application.execution.pty_session import PtyInput, PtySession
from jeff.infrastructure.runtime_execution import pty_guest_startup as startup
from jeff.infrastructure.runtime_execution.pty_admission import (
    AuthenticatedPtyHandoff,
    PtyApprovalEnvelope,
    PtyClaimHandoff,
    _authenticate,
)
from jeff.infrastructure.runtime_execution.pty_parent import ChildEnd, InputFrame, MasterOutput, ParentResult

from test_pty_bridge import FakeMaster
from test_pty_session import _pending, _request


@pytest.mark.parametrize("fault", [None, "bad_tag", "challenge", "expired", "allocate", "launch", "close"])
def test_startup_requires_admission_before_any_effect(
    fault: str | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pending = _pending()
    review = PtyApprovalEnvelope(
        action="interactive_pty_v1", approval_id=uuid4(), owner_id=pending.owner_instance_id,
        job_id=pending.job_id, session_id=pending.session_id, grant=pending.grant,
    )
    key, challenge, claim = b"x" * 32, "b" * 64, uuid4()
    payload = PtyClaimHandoff(
        kind="interactive_claim_v1", approval_digest=review.digest, claim_id=claim,
        guest_challenge="c" * 64 if fault == "challenge" else challenge,
    )
    handoff = AuthenticatedPtyHandoff(
        payload=payload, authenticator="0" * 64 if fault == "bad_tag" else _authenticate(payload, key),
    )
    steps: list[object] = []
    master = FakeMaster(pending)
    now = 100

    class IO:
        frame_fd = 8

        def receive_handoff(self, *, deadline_ms: int) -> AuthenticatedPtyHandoff:
            nonlocal now
            steps.append("receive")
            assert deadline_ms == 150
            if fault == "expired":
                now = deadline_ms
            return handoff

        def launch_fixture(self, slave_fd: int, session: PtySession, *, deadline_ms: int) -> None:
            assert slave_fd == 9 and session.stage == "active" and deadline_ms == 150
            steps.append("launch")
            if fault == "launch":
                raise OSError("synthetic lost launch acknowledgement")

        def lifecycle(self) -> None:
            raise AssertionError("Fake event source supplies the lifecycle")

        def publish(self, text: str, deadline_ms: int) -> None:
            assert deadline_ms == 1100
            steps.append(text)

        def request_owned_stop(self) -> None:
            steps.append("stop")

    @contextmanager
    def allocate(session: PtySession):
        assert session.stage == "active" and session.admitted_at_ms == 100
        steps.append("allocate")
        if fault == "allocate":
            raise OSError("synthetic setup failure")
        try:
            yield SimpleNamespace(master=master, slave_fd=9, close_slave=lambda: steps.append("close-slave"))
        finally:
            steps.append("release")
            if fault == "close":
                raise OSError("synthetic close failure")

    class DescriptorIO:
        def __init__(self, session, fd, observed, *, clock_ms, lifecycle, publish, stop):
            assert session.stage == "active" and fd == 8 and observed is master
            steps.append("bind")
            self._events = iter([
                InputFrame(encode_pty_frame(_request(session, PtyInput(data=b"x\n")))),
                MasterOutput(b"echo: x\n"), ChildEnd("exited", 7),
            ])
            self._publish, self.request_owned_stop = publish, stop

        def next_event(self, *, deadline_ms: int):
            assert deadline_ms == 1100 and "close-slave" in steps
            return next(self._events)

        def publish_output(self, text: str, *, deadline_ms: int) -> None:
            self._publish(text, deadline_ms)

    monkeypatch.setattr(startup, "allocate_guest_pty", allocate)
    monkeypatch.setattr(startup, "GuestDescriptorIO", DescriptorIO)
    guard = startup.GuestStartup(
        pending, review, expected_claim_id=claim, guest_challenge=challenge, key=key,
        startup_deadline_ms=150, clock_ms=lambda: now, io=IO(),
    )
    if fault in ("bad_tag", "challenge", "expired", "allocate"):
        with pytest.raises(PtyFrameFault):
            guard.run()
        assert steps == (["receive", "allocate"] if fault == "allocate" else ["receive"])
        assert not master.calls
    elif fault == "launch":
        assert guard.run() == ParentResult("unknown", stop_requested=True)
        assert steps == ["receive", "allocate", "bind", "launch", "release", "stop"]
        assert not master.calls
    else:
        result = guard.run()
        assert result == (ParentResult("unknown") if fault == "close" else ParentResult("exited", 7))
        assert steps == ["receive", "allocate", "bind", "launch", "close-slave", "echo: x\n", "release"]
        assert master.calls == [b"x\n"]
    with pytest.raises(PtyFrameFault, match="already consumed"):
        guard.run()
