"""Fixed-program PTY policy without creating a terminal or launching a job."""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from jeff.application.execution.pty_session import (
    PtyCancel,
    PtyGrant,
    PtyInput,
    PtyRequest,
    PtyResize,
    PtySession,
)


def _pending() -> PtySession:
    return PtySession(
        session_id=uuid4(),
        owner_instance_id=uuid4(),
        job_id=uuid4(),
        grant=PtyGrant(
            job_manifest_digest="a" * 64,
            pty_backend_digest="b" * 64,
            input_budget=4,
            resize_budget=1,
            lifetime_ms=1000,
        ),
    )


def _admit(pending: PtySession) -> PtySession:
    return pending.admit(
        pending.grant.digest,
        owner=pending.owner_instance_id,
        job=pending.job_id,
        now_ms=100,
    )


def _request(session: PtySession, action: PtyInput | PtyResize | PtyCancel) -> PtyRequest:
    return PtyRequest(session_id=session.session_id, sequence=session.sequence + 1, action=action)


def test_only_exact_review_can_open_input() -> None:
    pending = _pending()
    request = _request(pending, PtyInput(data=b"x"))
    with pytest.raises(ValueError, match="not accepting"):
        pending.accept(request, now_ms=100)
    with pytest.raises(ValueError, match="reviewed owner"):
        pending.admit(pending.grant.digest, owner=uuid4(), job=pending.job_id, now_ms=100)
    with pytest.raises(ValueError, match="reviewed owner"):
        pending.admit("c" * 64, owner=pending.owner_instance_id, job=pending.job_id, now_ms=100)
    active = _admit(pending)
    assert active.accept(request, now_ms=101).input_used == 1
    with pytest.raises(ValueError, match="reviewed owner"):
        _admit(active)
    with pytest.raises(ValidationError, match="fixed PTY fixture"):
        PtyGrant.model_validate(pending.grant.model_dump() | {"argv": ("/bin/sh",)})


def test_bounded_interaction_rejects_replay_or_different_session() -> None:
    session = _admit(_pending())
    first = _request(session, PtyInput(data=b"abc\n"))
    session = session.accept(first, now_ms=110)
    with pytest.raises(ValueError, match="do not replay"):
        session.accept(first, now_ms=111)
    with pytest.raises(ValueError, match="not accepting"):
        session.accept(first.model_copy(update={"session_id": uuid4()}), now_ms=111)
    with pytest.raises(ValidationError, match="Invalid PTY session facts"):
        session.accept(_request(session, PtyInput(data=b"x")), now_ms=111)
    resize = PtyResize(rows=40, columns=120)
    session = session.accept(_request(session, resize), now_ms=112)
    with pytest.raises(ValidationError, match="Invalid PTY session facts"):
        session.accept(_request(session, resize), now_ms=113)
    with pytest.raises(ValidationError):
        PtyResize(rows=81, columns=120)
    with pytest.raises(ValidationError):
        PtyResize(rows=24, columns=9)
    for data in (b"\x03", b"\x1b[A", b"x" * 129):
        with pytest.raises(ValidationError):
            PtyInput(data=data)


def test_expiry_disables_input_but_still_allows_owned_cancel() -> None:
    session = _admit(_pending())
    request = _request(session, PtyInput(data=b"x"))
    with pytest.raises(ValueError, match="clock is unconfirmed"):
        session.accept(request, now_ms=99)
    with pytest.raises(ValueError, match="only cancellation"):
        session.accept(request, now_ms=1100)
    with pytest.raises(ValueError, match="Invalid PTY terminal"):
        session.finish("cancelled", now_ms=1100)
    stopping = session.accept(_request(session, PtyCancel()), now_ms=1100)
    assert stopping.stage == "stopping"
    with pytest.raises(ValueError, match="not accepting"):
        stopping.accept(_request(stopping, PtyInput(data=b"x")), now_ms=1101)
    assert stopping.finish("cancelled", now_ms=1102).stage == "cancelled"
    assert stopping.finish("unknown", now_ms=1102).stage == "unknown"


def test_exit_is_terminal_and_requires_an_observed_exit_code() -> None:
    active = _admit(_pending())
    with pytest.raises(ValidationError, match="Invalid PTY session facts"):
        active.finish("exited", now_ms=101)
    exited = active.finish("exited", now_ms=101, exit_code=7)
    assert exited.exit_code == 7
    with pytest.raises(ValueError, match="not accepting"):
        exited.accept(_request(exited, PtyInput(data=b"x")), now_ms=102)
    with pytest.raises(ValueError, match="Invalid PTY terminal"):
        exited.finish("unknown", now_ms=102)
