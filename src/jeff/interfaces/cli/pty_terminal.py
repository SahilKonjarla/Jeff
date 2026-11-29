"""Local terminal driver for one approved, fixed-program PTY attachment."""

import errno
import json
import os
import selectors
import stat
import termios
import time
import tty
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Literal, Protocol
from uuid import UUID

import typer

from jeff.application.execution.pty_session import (
    NativeTerminalGrant,
    PtyCancel,
    PtyInput,
    PtyRequest,
    PtyResize,
)
from jeff.application.execution.pty_terminal import TerminalAttachment, TerminalEnd, TerminalOutput
from jeff.application.runtime import ControlFault

_INPUT_BUDGET_MS = 500
_COMPLETION_BUDGET_MS = 5000
_MAX_INPUT_FRAME = 128
_MAX_OUTPUT_BYTES = 16384
_UNKNOWN = TerminalEnd("unknown")


class TerminalIO(Protocol):
    def activate(self) -> AbstractContextManager[None]: ...

    def read(self, *, limit: int) -> bytes | None:
        """Return None if idle or empty bytes on EOF."""
        ...

    def size(self) -> tuple[int, int]: ...

    def write(self, text: str) -> None: ...


class PosixTerminal:
    """Use inherited interactive descriptors; never launch a separate terminal process."""

    def __init__(self, input_fd: int, output_fd: int) -> None:
        self._input = input_fd
        self._output = output_fd

    @contextmanager
    def activate(self) -> Iterator[None]:
        if not os.isatty(self._input) or not os.isatty(self._output):
            raise OSError(errno.ENOTTY, "A local terminal is required")
        original = termios.tcgetattr(self._input)
        try:
            tty.setraw(self._input, termios.TCSANOW)
            yield
        finally:
            termios.tcsetattr(self._input, termios.TCSAFLUSH, original)

    def read(self, *, limit: int) -> bytes | None:
        with selectors.DefaultSelector() as poll:
            poll.register(self._input, selectors.EVENT_READ)
            return os.read(self._input, limit) if poll.select(0) else None

    def size(self) -> tuple[int, int]:
        return termios.tcgetwinsize(self._output)

    def write(self, text: str) -> None:
        data = text.replace("\n", "\r\n").encode("ascii")
        if os.write(self._output, data) != len(data):
            raise OSError(errno.EIO, "Incomplete terminal output")


def _monotonic_ms() -> int:
    return time.monotonic_ns() // 1_000_000


def drive_terminal(
    attachment: TerminalAttachment,
    terminal: TerminalIO,
    *,
    clock: Callable[[], int] = _monotonic_ms,
) -> TerminalEnd:
    """Render output and relay only typed events. Never retry an uncertain mutation."""
    session = attachment.session
    grant = session.grant
    if session.stage != "active" or session.admitted_at_ms is None:
        return _UNKNOWN
    deadline = session.admitted_at_ms + grant.lifetime_ms
    sequence = session.sequence + 1
    input_remaining = grant.input_budget - session.input_used
    resizes_remaining = grant.resize_budget - session.resizes_used
    total_output = 0
    previous_size = (grant.rows, grant.columns) if session.resizes_used == 0 else None
    cancelling = False
    pending = bytearray()

    def send(action: PtyInput | PtyResize | PtyCancel) -> bool:
        nonlocal sequence
        now = clock()
        if now >= deadline:
            return False
        request = PtyRequest(session_id=session.session_id, sequence=sequence, action=action)
        budget = _COMPLETION_BUDGET_MS if isinstance(action, PtyCancel) else _INPUT_BUDGET_MS
        ack: Literal["accepted", "unknown"] = attachment.submit(
            request,
            deadline_ms=min(now + budget, deadline),
        )
        if ack != "accepted":
            return False
        sequence += 1
        return True

    try:
        with terminal.activate():
            while clock() < deadline:
                if not cancelling:
                    data = terminal.read(limit=_MAX_INPUT_FRAME)
                    if data == b"" or (data is not None and b"\x03" in data):
                        if not send(PtyCancel()):
                            return _UNKNOWN
                        cancelling = True
                    else:
                        rows, columns = terminal.size()
                        size = (rows, columns)
                        if (
                            resizes_remaining
                            and size != previous_size
                            and (2 <= rows <= 80 and 10 <= columns <= 240)
                        ):
                            if not send(PtyResize(rows=rows, columns=columns)):
                                return _UNKNOWN
                            previous_size = size
                            resizes_remaining -= 1
                        for byte in data or b"":
                            if byte in (8, 127):
                                del pending[-1:]
                            elif byte in (10, 13):
                                if len(pending) < input_remaining:
                                    payload = bytes(pending) + b"\n"
                                    if not send(PtyInput(data=payload)):
                                        return _UNKNOWN
                                    input_remaining -= len(payload)
                                pending.clear()
                            elif 32 <= byte <= 126 and len(pending) < min(
                                _MAX_INPUT_FRAME - 1,
                                input_remaining - 1,
                            ):
                                pending.append(byte)
                event = attachment.receive(
                    deadline_ms=min(clock() + _COMPLETION_BUDGET_MS, deadline)
                )
                if isinstance(event, TerminalEnd):
                    return event
                if isinstance(event, TerminalOutput):
                    total_output += len(event.text)
                    if total_output > _MAX_OUTPUT_BYTES or any(
                        char != "\n" and not " " <= char <= "~" for char in event.text
                    ):
                        return _UNKNOWN
                    terminal.write(event.text)
    except (OSError, ValueError, TimeoutError, KeyboardInterrupt):
        return _UNKNOWN
    return _UNKNOWN


def register_terminal_request(
    app: typer.Typer,
    exchange: Callable[[UUID, bytes], dict[str, object]],
    *,
    review: bool = False,
) -> None:
    name = "terminal-review" if review else "terminal-start"
    help_text = (
        "Propose, inspect, approve, or deny one scoped PTY review request."
        if review
        else "Start one already-approved PTY request and print its attachment IDs."
    )

    @app.command(name, help=help_text)
    def terminal_request(instance: UUID, reviewed_request: Path) -> None:
        try:
            if reviewed_request.suffix != ".json":
                raise ValueError
            fd = os.open(
                reviewed_request, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
            )
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or not 1 <= info.st_size <= 65536:
                    raise ValueError
                payload = stream.read(65537)
                if len(payload) != info.st_size:
                    raise ValueError
        except (OSError, ValueError):
            typer.echo("A bounded reviewed request JSON file is required.", err=True)
            raise typer.Exit(1) from None
        try:
            result = exchange(instance, payload)
        except ValueError:
            typer.echo("Reviewed PTY request is invalid.", err=True)
            raise typer.Exit(1) from None
        except (ControlFault, OSError):
            typer.echo("PTY request outcome unconfirmed; do not replay the mutation.", err=True)
            raise typer.Exit(1) from None
        typer.echo(json.dumps(result, separators=(",", ":")))
        if result.get("outcome") != ("recorded" if review else "ready"):
            raise typer.Exit(1)


def register_terminal_attach(
    app: typer.Typer,
    attach: Callable[[UUID, UUID, UUID], TerminalAttachment],
) -> None:
    @app.command("terminal-attach")
    def terminal_attach(instance: UUID, job: UUID, session: UUID) -> None:
        """Open a visible terminal for one already-approved, ready session."""
        if not os.isatty(0) or not os.isatty(1):
            typer.echo("A local interactive terminal is required.", err=True)
            raise typer.Exit(1)
        native = False
        try:
            attachment = attach(instance, job, session)
            native = isinstance(attachment.session.grant, NativeTerminalGrant)
            result = drive_terminal(attachment, PosixTerminal(0, 1))
        except (ControlFault, OSError, ValueError):
            result = _UNKNOWN
        if result.outcome == "cancelled":
            typer.echo(
                "Cancelled; owned native child exit confirmed."
                if native
                else "Cancelled; owned container removal confirmed.",
                err=True,
            )
            raise typer.Exit(130)
        if result.outcome == "exited" and result.exit_code is not None:
            raise typer.Exit(result.exit_code)
        typer.echo("Terminal outcome unconfirmed; do not retry the launch.", err=True)
        raise typer.Exit(1)
