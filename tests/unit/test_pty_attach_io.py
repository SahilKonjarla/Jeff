"""Captured-attachment bootstrap with fake descriptors; no child or device I/O."""

import stat
from types import SimpleNamespace

import pytest

from jeff.application.execution.pty_frames import PtyFrameFault
from jeff.infrastructure.runtime_execution import pty_attach_io as attachment
from jeff.infrastructure.runtime_execution.pty_bootstrap import _CHALLENGE, _HANDOFF


@pytest.mark.parametrize(
    "fault", [None, "changed", "wrong_mode", "alias", "timeout", "partial", "unverified"]
)
def test_bootstrap_uses_only_guard_stderr_and_control_input(
    fault: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    challenge = _CHALLENGE.pack(b"JPQ1", b"x" * 32)
    handoff = _HANDOFF.pack(b"JPH1", b"y" * 32, b"a" * 32, b"b" * 16, b"x" * 32, b"c" * 32)
    pipes = {8: 108, 9: 109, 10: 109 if fault == "alias" else 110}
    original = SimpleNamespace(
        stdin=SimpleNamespace(fileno=lambda: 8),
        stdout=SimpleNamespace(fileno=lambda: 9),
        stderr=SimpleNamespace(fileno=lambda: 10),
    )
    reads: list[tuple[int, int]] = []
    writes: list[int] = []
    polls: list[int] = []
    remaining = challenge

    def read(fd: int, limit: int) -> bytes:
        nonlocal remaining
        assert fd == 10
        reads.append((fd, limit))
        chunk, remaining = remaining[:limit], remaining[limit:]
        return chunk

    def write(fd: int, data: bytes) -> int:
        assert fd == 8 and data == handoff
        writes.append(fd)
        return len(data) - int(fault == "partial")

    def verify(capture: attachment.InteractiveCapture, deadline_ms: int) -> None:
        assert capture is original and deadline_ms == 200
        if fault == "unverified":
            raise OSError("synthetic unverified guard")

    def poll(fd: int, event: int, timeout: float) -> bool:
        assert timeout == 0.1 and fd in (8, 10)
        polls.append(fd)
        if fault == "changed":
            pipes[10] = 410
        return fault != "timeout"

    monkeypatch.setattr(
        attachment,
        "os",
        SimpleNamespace(
            O_WRONLY=1,
            O_RDONLY=0,
            O_ACCMODE=3,
            O_NONBLOCK=4,
            read=read,
            write=write,
            fstat=lambda fd: SimpleNamespace(st_mode=stat.S_IFIFO, st_dev=2, st_ino=pipes[fd]),
        ),
    )
    monkeypatch.setattr(
        attachment,
        "fcntl",
        SimpleNamespace(
            F_GETFL=3,
            fcntl=lambda fd, operation: 5 if fd == 8 or fault == "wrong_mode" and fd == 10 else 4,
        ),
    )
    monkeypatch.setattr(attachment, "_ready", poll)
    if fault in ("wrong_mode", "alias"):
        with pytest.raises(PtyFrameFault, match="identity is unconfirmed"):
            attachment.CapturedPtyBootstrapIO(
                original, clock_ms=lambda: 100, require_verified=verify
            )
        assert not polls and not reads and not writes
        return
    adapter = attachment.CapturedPtyBootstrapIO(
        original, clock_ms=lambda: 100, require_verified=verify
    )
    if fault in ("changed", "timeout", "unverified"):
        with pytest.raises(PtyFrameFault, match="challenge is unconfirmed"):
            adapter.read(4, deadline_ms=200)
        assert not reads and not writes
    else:
        assert (
            adapter.read(4, deadline_ms=200) + adapter.read(len(challenge) - 4, deadline_ms=200)
            == challenge
        )
        if fault == "partial":
            with pytest.raises(PtyFrameFault, match="write is unconfirmed"):
                adapter.write(handoff, deadline_ms=200)
        else:
            assert adapter.write(handoff, deadline_ms=200) == len(handoff)
        assert reads == [(10, 4), (10, len(challenge) - 4)] and writes == [8]
    count = len(polls)
    with pytest.raises(PtyFrameFault, match="do not replay"):
        adapter.write(handoff, deadline_ms=200)
    assert len(polls) == count
