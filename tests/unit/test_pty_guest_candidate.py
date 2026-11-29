"""Candidate failure-stage diagnostics, with synthetic child and pipe events only."""

import errno
import hashlib
import io
import os
import stat
import subprocess
from types import SimpleNamespace
from typing import Self, cast
from uuid import uuid4

import pytest

from scripts import pty_guest_candidate as candidate


@pytest.mark.parametrize(
    ("fault", "descriptor", "payload", "reason"),
    [
        ("deadline", 0, b"", "deadline_elapsed"),
        ("input_closed", 0, b"", "input_eof"),
        ("unexpected_output", 8, b"untrusted error data\n", "output_refused"),
        ("secret_output", 8, b"echo: token=synthetic\n", "output_refused"),
        ("wrong_first_line", 8, b"bye\n", "ready_missing"),
        ("ready_crlf", 8, b"pty fixture ready\r\n", "output_ready_crlf"),
        ("traceback", 8, b"Traceback (most recent call last):\n", "output_python_traceback"),
        ("python_startup", 8, b"Fatal Python error: withheld details\n", "output_python_startup"),
        (
            "python_file",
            8,
            b"/usr/local/bin/python: can't open file 'withheld'\n",
            "output_python_file",
        ),
        (
            "file_missing",
            8,
            b"python: can't open file 'withheld': [Errno 2] detail\n",
            "output_python_file_not_found",
        ),
        (
            "file_denied",
            8,
            b"python: can't open file 'withheld': [Errno 13] detail\n",
            "output_python_file_permission_denied",
        ),
        (
            "file_eperm",
            8,
            b"python: can't open file 'withheld': [Errno 1] detail\n",
            "output_python_file_not_permitted",
        ),
        ("long_output", 8, b"x" * 161, "output_line_limit"),
    ],
)
def test_terminal_exchange_reports_fixed_reason_without_publishing_raw_data(
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    descriptor: int,
    payload: bytes,
    reason: str,
) -> None:
    class Poller:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def register(self, fd: int, event: int) -> None:
            assert fd in (0, 8) and event == 1

        def select(self, timeout: float) -> list[tuple[SimpleNamespace, int]]:
            assert timeout > 0
            return [(SimpleNamespace(fd=descriptor), 1)]

    def read(fd: int, size: int) -> bytes:
        assert fd == descriptor and len(payload) <= size
        return payload

    def forbidden(*_: object) -> None:
        pytest.fail("Refused output must not be published")

    monkeypatch.setattr(
        candidate, "time", SimpleNamespace(monotonic=lambda: 2 if fault == "deadline" else 1)
    )
    monkeypatch.setattr(candidate, "os", SimpleNamespace(read=read))
    monkeypatch.setattr(candidate, "_write", forbidden)
    monkeypatch.setattr(
        candidate, "selectors", SimpleNamespace(DefaultSelector=Poller, EVENT_READ=1)
    )
    with pytest.raises(candidate.TerminalRefused) as caught:
        child = cast(subprocess.Popen[bytes], SimpleNamespace(poll=lambda: None))
        candidate._terminal_stage(8, child, uuid4(), {}, 2)
    assert caught.value.code == reason


@pytest.mark.parametrize("fault", [None, "changed", "oversize", "not_regular", "denied"])
def test_preflight_checks_only_the_pinned_fixture_before_handoff(
    monkeypatch: pytest.MonkeyPatch,
    fault: str | None,
) -> None:
    script = b"synthetic fixture\n"
    payload = io.BytesIO(b"changed" if fault == "changed" else script)
    opened: list[str] = []

    def open_fixture(path: str, flags: int) -> int:
        assert path == "/opt/jeff/pty_fixture.py"
        assert flags == os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
        opened.append(path)
        if fault == "denied":
            raise PermissionError(errno.EACCES, "withheld")
        return 8

    monkeypatch.setattr(candidate, "_FIXTURE_SHA256", hashlib.sha256(script).hexdigest())
    monkeypatch.setattr(
        candidate,
        "os",
        SimpleNamespace(
            open=open_fixture,
            fdopen=lambda fd, mode: payload,
            fstat=lambda fd: SimpleNamespace(
                st_mode=stat.S_IFDIR if fault == "not_regular" else stat.S_IFREG,
                st_size=8193 if fault == "oversize" else len(payload.getvalue()),
            ),
            O_RDONLY=os.O_RDONLY,
            O_CLOEXEC=os.O_CLOEXEC,
            O_NOFOLLOW=os.O_NOFOLLOW,
            O_NONBLOCK=os.O_NONBLOCK,
        ),
    )
    if fault is None:
        candidate._preflight_fixture()
    else:
        with pytest.raises(PermissionError if fault == "denied" else candidate.Refused):
            candidate._preflight_fixture()
    assert opened == ["/opt/jeff/pty_fixture.py"]
    if fault != "denied":
        assert payload.closed


def test_drained_pty_with_early_child_exit_is_not_input_eof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Poller:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def register(self, fd: int, event: int) -> None:
            assert fd in (0, 8) and event == 1

        def unregister(self, fd: int) -> None:
            assert fd in (0, 8)

        def select(self, timeout: float) -> list[tuple[SimpleNamespace, int]]:
            assert timeout > 0
            return [(SimpleNamespace(fd=8), 1)]

    def eof(fd: int, size: int) -> bytes:
        assert fd == 8 and size == 1024
        raise OSError(errno.EIO, "synthetic PTY hang-up")

    monkeypatch.setattr(candidate, "time", SimpleNamespace(monotonic=lambda: 1))
    monkeypatch.setattr(candidate, "os", SimpleNamespace(read=eof))
    monkeypatch.setattr(
        candidate, "selectors", SimpleNamespace(DefaultSelector=Poller, EVENT_READ=1)
    )
    with pytest.raises(candidate.FixtureNotReady) as caught:
        child = cast(subprocess.Popen[bytes], SimpleNamespace(poll=lambda: 126))
        candidate._terminal_stage(8, child, uuid4(), {}, 2)
    assert caught.value.child_exit == 126
