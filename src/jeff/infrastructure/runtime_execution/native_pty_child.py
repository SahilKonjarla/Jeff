"""One native fixture child; cancellation never takes a caller-supplied PID."""

import errno
import os
import re
import selectors
import signal
import stat
import subprocess
import sys
import termios
import tty
from collections import deque
from pathlib import Path
from threading import get_ident
from typing import Protocol
from uuid import UUID

from jeff.application.execution.native_pty import (
    NativePtyArtifact,
    NativePtyLaunchContext,
    NativePtyManifest,
)
from jeff.application.execution.pty_frames import decode_pty_frame
from jeff.application.execution.pty_session import PtyInput, PtyRequest, PtyResize
from jeff.application.execution.pty_terminal import TerminalEnd, TerminalOutput

from .native_pty_artifact import NativePtyFault, _budget, _safe_directories, verify_native_bundle


class NativePtyJournal(Protocol):
    """Only the original worker may consume a fresh claim and record its owned effects."""

    def launch_intent(
        self, job: UUID, claim: UUID, manifest: NativePtyManifest, *, deadline: float
    ) -> None:
        """Raise unless this exact fresh claim and its launch intent are confirmed."""
        ...

    def child_started(self, job: UUID, claim: UUID, pid: int, *, deadline: float) -> None: ...

    def stop_intent(self, job: UUID, claim: UUID, *, deadline: float) -> None: ...

    def cancelled(self, job: UUID, claim: UUID, *, deadline: float) -> None: ...

    def exited(self, job: UUID, claim: UUID, code: int, *, deadline: float) -> None: ...


class NativePtyChild:
    """Uncomposed worker-owned state. Captures are not recoverable from journal facts."""

    def __init__(
        self, bundle: Path, installed: NativePtyArtifact, workspace: Path, journal: NativePtyJournal
    ) -> None:
        self._bundle, self._installed, self._workspace, self._journal = (
            bundle,
            installed,
            workspace,
            journal,
        )
        self._worker = get_ident()
        self._process: subprocess.Popen[bytes] | None = None
        self._master: int | None = None
        self._attempted = False
        self._stopping = False
        self._bound: tuple[UUID, UUID] | None = None

    def start(
        self, manifest: NativePtyManifest, job: UUID, claim: UUID, *, deadline: float
    ) -> None:
        """Spawn only the reviewed helper with the exact cwd and environment."""
        if self._attempted or get_ident() != self._worker:
            raise NativePtyFault("Native terminal launch is unavailable; do not replay.")
        self._attempted = True
        if (
            sys.platform != "darwin"
            or os.uname().machine != "arm64"
            or manifest.artifact != self._installed
        ):
            raise NativePtyFault("Native terminal target is not qualified.")
        context = manifest.launch_context
        if context is None or context != NativePtyLaunchContext.for_workspace(self._workspace):
            raise NativePtyFault("Native terminal launch context does not match the review.")

        def workspace_identity() -> tuple[int, int]:
            _safe_directories(context.working_directory)
            facts = context.working_directory.lstat()
            if (
                facts.st_uid != os.geteuid()
                or stat.S_IMODE(facts.st_mode) != 0o700
                or context.working_directory.is_relative_to(manifest.canonical_root)
                or self._bundle.is_relative_to(manifest.canonical_root)
            ):
                raise NativePtyFault("Native terminal workspace is unsafe.")
            return facts.st_dev, facts.st_ino

        identity = workspace_identity()
        binary = verify_native_bundle(self._bundle, self._installed, deadline=deadline)
        self._journal.launch_intent(job, claim, manifest, deadline=deadline)
        _budget(deadline)
        # Revalidate after the journal acknowledgement, before borrowing a PTY or spawning.
        if verify_native_bundle(self._bundle, self._installed, deadline=deadline) != binary:
            raise NativePtyFault("Native terminal artifact changed before dispatch.")
        if workspace_identity() != identity:
            raise NativePtyFault("Native terminal workspace changed before dispatch.")
        master, slave = os.openpty()
        self._master = master
        try:
            tty.setraw(slave)
            termios.tcsetwinsize(slave, (manifest.rows, manifest.columns))
            os.set_blocking(master, False)
            _budget(deadline)
            self._process = subprocess.Popen(
                (str(binary),),
                cwd=context.working_directory,
                env=dict(context.environment),
                stdin=slave,
                stdout=slave,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
            # Retain this exact object even if the deadline or birth journal fails afterward.
            _budget(deadline)
            self._journal.child_started(job, claim, self._process.pid, deadline=deadline)
            _budget(deadline)
            self._bound = (job, claim)
        finally:
            os.close(slave)
            if self._process is None:
                os.close(master)
                self._master = None

    def cancel(self, *, deadline: float) -> TerminalEnd:
        """Signal the retained child only; a journaled PID is never a handle."""
        unknown = TerminalEnd("unknown")
        child, bound = self._process, self._bound
        if get_ident() != self._worker or self._stopping or child is None or bound is None:
            return unknown
        self._stopping = True
        try:
            _budget(deadline)
            if child.poll() is not None:
                return unknown
            self._journal.stop_intent(*bound, deadline=deadline)
            _budget(deadline)
            if child.poll() is not None:
                return unknown
            # No process-group signaling, descendant discovery, or fallback if uncertain.
            child.send_signal(signal.SIGTERM)
            if child.wait(timeout=_budget(deadline)) != -signal.SIGTERM:
                return unknown
            if self._master is not None:
                os.close(self._master)
                self._master = None
            self._journal.cancelled(*bound, deadline=deadline)
            _budget(deadline)
        except Exception:
            return unknown
        return TerminalEnd("cancelled")

    def terminal_lane(self, session: UUID) -> "NativeTerminalLane":
        return NativeTerminalLane(self, session)

    def _finish(self, deadline: float) -> TerminalEnd:
        child, bound = self._process, self._bound
        if get_ident() != self._worker or self._stopping or child is None or bound is None:
            return TerminalEnd("unknown")
        self._stopping = True
        code = child.wait(timeout=_budget(deadline))
        if self._master is not None:
            master, self._master = self._master, None
            os.close(master)
        if not 0 <= code <= 255:
            return TerminalEnd("unknown")
        self._journal.exited(*bound, code, deadline=deadline)
        _budget(deadline)
        return TerminalEnd("exited", code)


_NATIVE_LINE = re.compile(
    rb"(?:native fixture ready|native fixture refused|echo: hello|bye|"
    rb"rows=[0-9]{1,2} columns=[0-9]{2,3})\n"
)


class NativeTerminalLane:
    """Use the original native master; no Docker framing, process selection, or shell."""

    def __init__(self, child: NativePtyChild, session: UUID) -> None:
        self._child, self._session = child, session
        self._fd = self._owned_fd()
        self._identity = self._descriptor()
        self._ready = False
        self._sealed = False
        self._total = 0
        self._line = bytearray()
        self._events: deque[TerminalOutput] = deque()

    def _owned_fd(self) -> int:
        child = self._child
        fd = child._master
        if get_ident() != child._worker or child._stopping or child._bound is None or fd is None:
            raise NativePtyFault("Native terminal capture is unavailable.")
        return fd

    def _descriptor(self) -> tuple[int, int, int]:
        info = os.fstat(self._fd)
        if not stat.S_ISCHR(info.st_mode) or not os.isatty(self._fd):
            raise NativePtyFault("Native terminal descriptor is unconfirmed.")
        return info.st_dev, info.st_ino, info.st_rdev

    def _check(self, deadline: float) -> float:
        if self._sealed or self._owned_fd() != self._fd or self._descriptor() != self._identity:
            raise NativePtyFault("Native terminal descriptor changed.")
        return _budget(deadline)

    def send_frame(self, frame: bytes, *, deadline_ms: int) -> int:
        request = decode_pty_frame(frame)  # The local frame never leaves the daemon.
        end = deadline_ms / 1000
        try:
            self._check(end)
            if request.session_id != self._session or not self._ready:
                raise NativePtyFault("Native terminal session is unavailable.")
            action = request.action
            if isinstance(action, PtyInput):
                with selectors.DefaultSelector() as poll:
                    poll.register(self._fd, selectors.EVENT_WRITE)
                    if not poll.select(self._check(end)):
                        raise NativePtyFault("Native terminal input unconfirmed.")
                self._check(end)
                if os.write(self._fd, action.data) != len(action.data):
                    raise NativePtyFault("Native terminal input unconfirmed.")
            elif isinstance(action, PtyResize):
                termios.tcsetwinsize(self._fd, (action.rows, action.columns))
            else:
                raise NativePtyFault("Native terminal action is unavailable.")
            self._check(end)
            return len(frame)
        except Exception:
            self._sealed = True
            raise

    def cancel(self, request: PtyRequest, *, deadline_ms: int) -> TerminalEnd:
        if request.session_id != self._session:
            return TerminalEnd("unknown")
        end = deadline_ms / 1000
        self._check(end)
        self._sealed = True
        return self._child.cancel(deadline=end)

    def receive(self, *, deadline_ms: int) -> TerminalOutput | TerminalEnd | None:
        end = deadline_ms / 1000
        try:
            self._check(end)
            if self._events:
                return self._events.popleft()
            with selectors.DefaultSelector() as poll:
                poll.register(self._fd, selectors.EVENT_READ)
                while not self._events:
                    left = self._check(end)
                    if not poll.select(min(left, 0.025) if self._ready else left):
                        return None
                    self._check(end)
                    try:
                        chunk = os.read(self._fd, 1024)
                    except BlockingIOError:
                        continue
                    except OSError as error:
                        if error.errno != errno.EIO:
                            raise
                        chunk = b""
                    if not chunk:
                        self._sealed = True
                        return (
                            self._child._finish(end) if not self._line else TerminalEnd("unknown")
                        )
                    self._total += len(chunk)
                    if self._total > 4096:
                        raise NativePtyFault("Native terminal output limit exceeded.")
                    for byte in chunk:
                        self._line.append(byte)
                        if len(self._line) > 80:
                            raise NativePtyFault("Native terminal output refused.")
                        if byte == 10:
                            if _NATIVE_LINE.fullmatch(self._line) is None:
                                raise NativePtyFault("Native terminal output refused.")
                            self._ready |= self._line == b"native fixture ready\n"
                            self._events.append(TerminalOutput(self._line.decode("ascii")))
                            self._line.clear()
            return self._events.popleft()
        except Exception:
            self._sealed = True
            return TerminalEnd("unknown")
