"""Prototype guest descriptor loop and the handoff facts shared with the controller."""

import errno
import fcntl
import os
import selectors
import stat
from collections.abc import Callable
from threading import get_ident
from typing import Protocol
from uuid import UUID

from jeff.application.execution._model import _Model
from jeff.application.execution.pty_frames import (
    PTY_HEADER_BYTES,
    PtyFrameFault,
    pty_payload_length,
)
from jeff.application.execution.pty_session import Digest, PtyGrant, PtySession

from .pty_bridge import GuestPtyMaster
from .pty_parent import ChildEnd, InputFrame, MasterOutput, OwnedCancel

Event = ChildEnd | InputFrame | MasterOutput | OwnedCancel


class VerifiedPtyAdmission(_Model):
    """Facts supplied by the trusted verifier, not an approval request or bearer token."""

    owner_id: UUID
    job_id: UUID
    session_id: UUID
    grant_digest: Digest
    job_manifest_digest: Digest
    backend_digest: Digest


class AdmissionVerifier(Protocol):
    def consume_live_admission(self, session: PtySession) -> VerifiedPtyAdmission:
        """Check and consume the single live handoff for the original owned claim."""
        ...


def admit_guest_session(
    session: PtySession, verifier: AdmissionVerifier, *, now_ms: int
) -> PtySession:
    """Require the backend verifier; pending facts alone cannot enable descriptor I/O."""
    if session.stage != "pending":
        raise PtyFrameFault("Interactive admission is not pending.")
    proof = verifier.consume_live_admission(session)
    grant = session.grant
    if not isinstance(grant, PtyGrant) or (
        proof.session_id,
        proof.job_manifest_digest,
        proof.backend_digest,
    ) != (session.session_id, grant.job_manifest_digest, grant.pty_backend_digest):
        raise PtyFrameFault("Interactive admission does not match the reviewed session.")
    return session.admit(proof.grant_digest, owner=proof.owner_id, job=proof.job_id, now_ms=now_ms)


def _pipe_identity(fd: int) -> tuple[int, int]:
    info = os.fstat(fd)
    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    if (
        not stat.S_ISFIFO(info.st_mode)
        or flags & os.O_ACCMODE != os.O_RDONLY
        or not flags & os.O_NONBLOCK
    ):
        raise PtyFrameFault("Expected the guard's captured nonblocking frame pipe.")
    return info.st_dev, info.st_ino


def _wait(fds: tuple[int, ...], timeout: float) -> set[int]:
    with selectors.DefaultSelector() as poller:
        for fd in fds:
            poller.register(fd, selectors.EVENT_READ)
        return {key.fd for key, _ in poller.select(timeout)}


class _FrameReader:
    """Read only the missing bytes of one frame. Never resynchronize after bad input."""

    def __init__(self, fd: int) -> None:
        self.fd = fd
        self._identity = _pipe_identity(fd)
        self._buffer = bytearray()
        self._expected = PTY_HEADER_BYTES

    def read(self) -> InputFrame | None:
        if _pipe_identity(self.fd) != self._identity:
            raise PtyFrameFault("Frame pipe identity changed.")
        remaining = self._expected - len(self._buffer)
        try:
            data = os.read(self.fd, remaining)
        except BlockingIOError:
            return None
        if not data:
            raise PtyFrameFault(
                "Truncated PTY frame." if self._buffer else "PTY frame pipe closed."
            )
        if len(data) > remaining:
            raise PtyFrameFault("PTY frame exceeded the bounded read.")
        self._buffer.extend(data)
        if len(self._buffer) < self._expected:
            return None
        if self._expected == PTY_HEADER_BYTES:
            self._expected += pty_payload_length(bytes(self._buffer))
            return None
        frame = InputFrame(bytes(self._buffer))
        self._buffer.clear()
        self._expected = PTY_HEADER_BYTES
        return frame


class GuestDescriptorIO:
    """Borrow the original frame pipe/master; never close, allocate or signal them."""

    def __init__(
        self,
        session: PtySession,
        frame_fd: int,
        master: GuestPtyMaster,
        *,
        clock_ms: Callable[[], int],
        lifecycle: Callable[[], ChildEnd | OwnedCancel | None],
        publish: Callable[[str, int], None],
        stop: Callable[[], None],
    ) -> None:
        if (
            session.stage != "active"
            or master.binding != (session.owner_instance_id, session.job_id, session.session_id)
            or type(frame_fd) is not int
            or frame_fd < 0
            or frame_fd == master.readable_fd()
        ):
            raise PtyFrameFault("Guest descriptors require the original admitted session.")
        self._reader, self._master = _FrameReader(frame_fd), master
        self._clock_ms, self._lifecycle = clock_ms, lifecycle
        self._publish, self._stop = publish, stop
        self._worker = get_ident()
        self._eof = False
        self._prefer_master = False
        self._child_end: ChildEnd | None = None

    def _require_worker(self) -> None:
        if get_ident() != self._worker:
            raise PtyFrameFault("Guest descriptor I/O requires its original worker.")

    def next_event(self, *, deadline_ms: int) -> Event | None:
        self._require_worker()
        last = self._clock_ms()
        if type(last) is not int or last < 0:
            raise PtyFrameFault("Guest descriptor clock is invalid.")
        while last < deadline_ms:
            if self._child_end is None:
                observation = (
                    self._lifecycle()
                )  # Nonblocking observation of the owned child/control lane.
                if isinstance(observation, OwnedCancel):
                    return observation
                if isinstance(observation, ChildEnd):
                    if observation.outcome == "unknown":
                        return observation
                    self._child_end = observation
                elif observation is not None:
                    raise PtyFrameFault("Invalid owned lifecycle event.")
            if self._eof and self._child_end is not None:
                return self._child_end
            master = None if self._eof else self._master.readable_fd()
            control = self._reader.fd if self._child_end is None and not self._eof else None
            fds = tuple(fd for fd in (master, control) if fd is not None)
            ready = _wait(fds, min(0.025, (deadline_ms - last) / 1000))
            now = self._clock_ms()
            if type(now) is not int or now < last:
                raise PtyFrameFault("Guest descriptor clock regressed.")
            last = now
            if now >= deadline_ms:
                return None
            if (
                master is not None
                and master in ready
                and (self._prefer_master or control not in ready)
            ):
                self._prefer_master = False
                try:
                    # Recheck after polling. The capability owns the read, not the integer.
                    data = os.read(self._master.readable_fd(), 1024)
                except BlockingIOError:
                    continue
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    data = b""  # Linux PTY hang-up is output EOF, not proof of child exit.
                if data:
                    return MasterOutput(data)
                self._eof = True
            elif control is not None and control in ready:
                self._prefer_master = True
                frame = self._reader.read()
                if frame is not None:
                    return frame
        return None

    def publish_output(self, text: str, *, deadline_ms: int) -> None:
        self._require_worker()
        self._publish(text, deadline_ms)

    def request_owned_stop(self) -> None:
        self._require_worker()
        self._stop()
