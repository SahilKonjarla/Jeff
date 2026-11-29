"""Private bootstrap over bounded in-memory I/O; no subprocess or terminal."""

import io
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from test_pty_session import _pending

from jeff.application.execution.pty_authority import (
    PtyAuthorityRecord,
    PtyAuthorityResult,
    PtyManifest,
)
from jeff.application.execution.pty_frames import PtyFrameFault
from jeff.application.execution.pty_session import PtyGrant, PtySession
from jeff.domain.execution import AuthorityState
from jeff.infrastructure.runtime_execution.pty_admission import (
    OneShotPtyAdmission,
    PtyHandoffIssuer,
)
from jeff.infrastructure.runtime_execution.pty_bootstrap import (
    _CHALLENGE,
    _HANDOFF,
    ControllerPtyBootstrap,
    GuestPtyBootstrap,
)
from jeff.infrastructure.runtime_execution.pty_guest_io import admit_guest_session

_CHOICE = b"c" * 32
_KEY = b"x" * 32


class Lane:
    def __init__(self, incoming: bytes, *, short: bool = False) -> None:
        self.source = io.BytesIO(incoming)
        self.writes: list[bytes] = []
        self.short = short

    def read(self, limit: int, *, deadline_ms: int) -> bytes:
        assert deadline_ms == 200 and 0 < limit <= _HANDOFF.size
        return self.source.read(min(limit, 7))

    def write(self, data: bytes, *, deadline_ms: int) -> int:
        assert deadline_ms == 200
        self.writes.append(data)
        return len(data) - int(self.short)


def _issuer() -> tuple[PtySession, UUID, PtyHandoffIssuer]:
    pending = _pending()
    assert isinstance(pending.grant, PtyGrant)
    claim, project = uuid4(), uuid4()
    manifest = PtyManifest(
        kind="interactive_pty_v1",
        project_id=project,
        canonical_root=Path("/fixture"),
        session_id=pending.session_id,
        grant=pending.grant,
    )
    record = PtyAuthorityRecord(
        proposal_id=uuid4(),
        approval_id=uuid4(),
        job_id=pending.job_id,
        project_id=project,
        canonical_root=manifest.canonical_root,
        owner_instance_id=pending.owner_instance_id,
        manifest=manifest,
        manifest_digest=manifest.digest,
        state=AuthorityState.CONSUMED,
        created_at_ms=1,
        expires_at_ms=10,
        claim_id=claim,
        claim_state="claimed",
        claimed_at_ms=2,
    )
    return pending, claim, PtyHandoffIssuer(PtyAuthorityResult(record=record, launch_claim=claim))


def test_one_shot_bootstrap_stops_at_the_next_interactive_frame() -> None:
    pending, claim, issuer = _issuer()
    challenge = _CHALLENGE.pack(b"JPQ1", _CHOICE)
    host = Lane(challenge)
    controller = ControllerPtyBootstrap(host, lambda: 100)
    controller.send(issuer, deadline_ms=200, random_bytes=lambda count: _KEY)
    assert len(host.writes) == 1 and len(host.writes[0]) == _HANDOFF.size
    guest = Lane(host.writes[0] + b"JPT1")
    startup = GuestPtyBootstrap(guest, lambda: 100)
    received = startup.receive(deadline_ms=200, random_bytes=lambda count: _CHOICE)
    assert guest.writes == [challenge] and guest.source.read() == b"JPT1"
    assert received.key == _KEY and _KEY.decode() not in repr(received)
    verifier = OneShotPtyAdmission.authenticate(
        issuer.review,
        expected_claim_id=claim,
        guest_challenge=_CHOICE.hex(),
        message=received.handoff,
        key=received.key,
    )
    assert admit_guest_session(pending, verifier, now_ms=100).stage == "active"
    with pytest.raises(PtyFrameFault, match="do not replay"):
        startup.receive(deadline_ms=200)
    with pytest.raises(PtyFrameFault, match="do not replay"):
        controller.send(issuer, deadline_ms=200)


@pytest.mark.parametrize("fault", ["truncated", "wrong_challenge", "tampered", "short_write"])
def test_guest_refuses_incomplete_or_mismatched_bootstrap(fault: str) -> None:
    _, _, issuer = _issuer()
    host = Lane(_CHALLENGE.pack(b"JPQ1", _CHOICE))
    ControllerPtyBootstrap(host, lambda: 100).send(
        issuer, deadline_ms=200, random_bytes=lambda n: _KEY
    )
    frame = host.writes[0]
    if fault == "tampered":
        frame = frame[:-1] + bytes([frame[-1] ^ 1])
    guest = Lane(frame[:-1] if fault == "truncated" else frame, short=fault == "short_write")
    startup = GuestPtyBootstrap(guest, lambda: 100)
    with pytest.raises(PtyFrameFault):
        startup.receive(
            deadline_ms=200,
            random_bytes=lambda n: b"d" * 32 if fault == "wrong_challenge" else _CHOICE,
        )
    with pytest.raises(PtyFrameFault, match="do not replay"):
        startup.receive(deadline_ms=200)
    assert len(guest.writes) == 1


@pytest.mark.parametrize("fault", ["timeout", "truncated", "short_write"])
def test_controller_does_not_retry_or_send_after_timeout(fault: str) -> None:
    _, _, issuer = _issuer()
    challenge = _CHALLENGE.pack(b"JPQ1", _CHOICE)
    lane = Lane(challenge[:-1] if fault == "truncated" else challenge, short=fault == "short_write")
    ticks = iter((100, 100, 200))
    controller = ControllerPtyBootstrap(
        lane, (lambda: next(ticks)) if fault == "timeout" else lambda: 100
    )
    with pytest.raises(PtyFrameFault):
        controller.send(issuer, deadline_ms=200, random_bytes=lambda n: _KEY)
    assert len(lane.writes) == (1 if fault == "short_write" else 0)
    with pytest.raises(PtyFrameFault, match="do not replay"):
        controller.send(issuer, deadline_ms=200)
