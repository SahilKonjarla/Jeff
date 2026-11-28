"""Admission and bounded guest descriptor events using fakes only."""

import errno
from collections import deque
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest

from jeff.application.execution.pty_frames import PTY_HEADER_BYTES, PtyFrameFault, encode_pty_frame
from jeff.application.execution.pty_session import PtyInput, PtySession
from jeff.infrastructure.runtime_execution import pty_guest_io as guest
from jeff.infrastructure.runtime_execution.pty_bridge import GuestPtyMaster
from jeff.infrastructure.runtime_execution.pty_parent import ChildEnd, InputFrame, MasterOutput

from test_pty_session import _admit, _pending, _request


@pytest.mark.parametrize("fault", [None, "owner", "job", "session", "grant", "manifest", "backend"])
def test_admission_is_bound_to_all_reviewed_identities(fault: str | None) -> None:
    pending = _pending()
    proof = guest.VerifiedPtyAdmission(
        owner_id=pending.owner_instance_id, job_id=pending.job_id, session_id=pending.session_id,
        grant_digest=pending.grant.digest, job_manifest_digest=pending.grant.job_manifest_digest,
        backend_digest=pending.grant.pty_backend_digest,
    )
    edits = {
        "owner": {"owner_id": uuid4()}, "job": {"job_id": uuid4()}, "session": {"session_id": uuid4()},
        "grant": {"grant_digest": "0" * 64}, "manifest": {"job_manifest_digest": "0" * 64},
        "backend": {"backend_digest": "0" * 64},
    }

    class Verifier:
        called = False

        def consume_live_admission(self, session: PtySession) -> guest.VerifiedPtyAdmission:
            assert session is pending and not self.called
            self.called = True
            return proof.model_copy(update=edits.get(fault, {}))

    verifier = Verifier()
    if fault is not None:
        with pytest.raises(ValueError):
            guest.admit_guest_session(pending, verifier, now_ms=100)
        assert verifier.called
    else:
        active = guest.admit_guest_session(pending, verifier, now_ms=100)
        assert active.stage == "active" and active.admitted_at_ms == 100
        with pytest.raises(PtyFrameFault, match="not pending"):
            guest.admit_guest_session(active, verifier, now_ms=101)


@pytest.mark.parametrize("fault", [None, "oversize", "truncated", "changed"])
def test_split_frame_reader_never_reads_past_one_bounded_frame(
    monkeypatch: pytest.MonkeyPatch, fault: str | None
) -> None:
    session = _admit(_pending())
    frame = encode_pty_frame(_request(session, PtyInput(data=b"a\n")))
    header = frame[:PTY_HEADER_BYTES]
    if fault == "oversize":
        header = header[:-2] + (129).to_bytes(2, "big")
    chunks = deque([header[:5], header[5:], b"a", b"" if fault == "truncated" else b"\n"])
    requests: list[int] = []

    def read(fd: int, size: int) -> bytes:
        assert fd == 8
        requests.append(size)
        return chunks.popleft()

    references = iter([(1, 2), (1, 2), (1, 2), (1, 3) if fault == "changed" else (1, 2), (1, 2)])
    monkeypatch.setattr(guest, "_pipe_identity", lambda fd: next(references))
    monkeypatch.setattr(guest, "os", SimpleNamespace(read=read))
    reader = guest._FrameReader(8)
    assert reader.read() is None
    if fault == "oversize":
        with pytest.raises(PtyFrameFault, match="Invalid PTY header"):
            reader.read()
        assert requests == [PTY_HEADER_BYTES, PTY_HEADER_BYTES - 5]
        return
    assert reader.read() is None
    if fault == "changed":
        with pytest.raises(PtyFrameFault, match="identity changed"):
            reader.read()
        assert len(requests) == 2
        return
    assert reader.read() is None
    if fault == "truncated":
        with pytest.raises(PtyFrameFault, match="Truncated"):
            reader.read()
    else:
        assert reader.read() == InputFrame(frame)
    assert requests == [PTY_HEADER_BYTES, PTY_HEADER_BYTES - 5, 2, 1]


@pytest.mark.parametrize("confirmed", [False, True])
def test_exit_requires_owned_status_and_drains_output(
    monkeypatch: pytest.MonkeyPatch, confirmed: bool
) -> None:
    session = _admit(_pending())
    master = cast(GuestPtyMaster, SimpleNamespace(
        binding=(session.owner_instance_id, session.job_id, session.session_id), readable_fd=lambda: 9,
    ))
    body = deque([b"last output\n", b""])

    def read(fd: int, size: int) -> bytes:
        assert (fd, size) == (9, 1024)
        chunk = body.popleft()
        if not chunk:
            raise OSError(errno.EIO, "synthetic Linux PTY EOF")
        return chunk

    def forbidden(*args: object) -> None:
        raise AssertionError("Reader may not publish or stop while reading")

    ticks = iter(range(100, 200))
    monkeypatch.setattr(guest, "_pipe_identity", lambda fd: (1, 2))
    monkeypatch.setattr(guest, "_wait", lambda fds, timeout: {9} if 9 in fds else set())
    monkeypatch.setattr(guest, "os", SimpleNamespace(read=read))
    source = guest.GuestDescriptorIO(
        session, 8, master, clock_ms=lambda: next(ticks),
        lifecycle=lambda: ChildEnd("exited", 7) if confirmed else None,
        publish=forbidden, stop=forbidden,
    )
    assert source.next_event(deadline_ms=104) == MasterOutput(b"last output\n")
    assert source.next_event(deadline_ms=104) == (ChildEnd("exited", 7) if confirmed else None)
    assert not body
