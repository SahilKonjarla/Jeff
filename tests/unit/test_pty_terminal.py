from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal, Never
from uuid import UUID, uuid4

import pytest
from typer.testing import CliRunner

from jeff.application.execution.pty_session import (
    PtyCancel,
    PtyGrant,
    PtyInput,
    PtyRequest,
    PtyResize,
    PtySession,
)
from jeff.application.execution.pty_terminal import TerminalEnd, TerminalOutput
from jeff.interfaces.cli.app import create_app
from jeff.interfaces.cli.pty_terminal import PosixTerminal, drive_terminal


def _unexpected_factory() -> Never:
    pytest.fail("Terminal commands must not construct an unrelated client.")


class FakeTerminal:
    def __init__(self, *reads: bytes | None) -> None:
        self.reads = deque(reads)
        self.output: list[str] = []
        self.active = False
        self.restored = False

    @contextmanager
    def activate(self) -> Iterator[None]:
        self.active = True
        try:
            yield
        finally:
            self.active = False
            self.restored = True

    def read(self, *, limit: int) -> bytes | None:
        assert self.active
        if not self.reads:
            return None
        data = self.reads.popleft()
        assert data is None or len(data) <= limit
        return data

    def size(self) -> tuple[int, int]:
        return 40, 120

    def write(self, text: str) -> None:
        assert self.active
        self.output.append(text)


class FakeAttachment:
    def __init__(
        self,
        events: list[TerminalOutput | TerminalEnd | None] | tuple[()] = (),
        *,
        ack: Literal["accepted", "unknown"] = "accepted",
        input_budget: int = 1024,
        resize_budget: int = 8,
    ) -> None:
        grant = PtyGrant(
            job_manifest_digest="a" * 64,
            pty_backend_digest="b" * 64,
            input_budget=input_budget,
            resize_budget=resize_budget,
        )
        session = PtySession(
            session_id=uuid4(), owner_instance_id=uuid4(), job_id=uuid4(), grant=grant
        )
        self.session = session.admit(
            grant.digest, owner=session.owner_instance_id, job=session.job_id, now_ms=100
        )
        self.events = deque(events)
        self.requests: list[PtyRequest] = []
        self.ack = ack

    def submit(self, request: PtyRequest, *, deadline_ms: int) -> Literal["accepted", "unknown"]:
        assert deadline_ms == (5101 if isinstance(request.action, PtyCancel) else 601)
        self.session = self.session.accept(request, now_ms=101)
        self.requests.append(request)
        return self.ack

    def receive(self, *, deadline_ms: int) -> TerminalOutput | TerminalEnd | None:
        assert deadline_ms == 5101
        return self.events.popleft()


def test_render_input_resize_and_owned_cancel() -> None:
    end = TerminalEnd("cancelled")
    attachment = FakeAttachment([TerminalOutput("pty fixture ready\n"), None, end])
    terminal = FakeTerminal(b"hel", b"lo\r", b"ignored\x03")
    # Clock is fixed so each test event gives deterministic request deadlines.
    assert drive_terminal(attachment, terminal, clock=lambda: 101) == end
    assert [r.sequence for r in attachment.requests] == [1, 2, 3]
    assert [r.action for r in attachment.requests] == [
        PtyResize(rows=40, columns=120),
        PtyInput(data=b"hello\n"),
        PtyCancel(),
    ]
    assert terminal.output == ["pty fixture ready\n"]
    assert terminal.restored


def test_uncertain_cancel_does_not_retry_or_claim_success() -> None:
    attachment = FakeAttachment(ack="unknown")
    terminal = FakeTerminal(b"\x03", b"\x03")
    assert drive_terminal(attachment, terminal, clock=lambda: 101) == TerminalEnd("unknown")
    assert [r.action for r in attachment.requests] == [PtyCancel()]
    assert terminal.restored


def test_input_and_resize_respect_remaining_budgets() -> None:
    attachment = FakeAttachment([None, TerminalEnd("exited", 0)], input_budget=3, resize_budget=0)
    terminal = FakeTerminal(b"hello\r", b"again\r")
    assert drive_terminal(attachment, terminal, clock=lambda: 101) == TerminalEnd("exited", 0)
    assert [r.action for r in attachment.requests] == [PtyInput(data=b"he\n")]
    assert terminal.restored


@pytest.mark.parametrize("text", ["\x1b[2J", "a" * 16385])
def test_invalid_output_is_never_displayed(text: str) -> None:
    attachment = FakeAttachment([TerminalOutput(text)], resize_budget=0)
    terminal = FakeTerminal()
    assert drive_terminal(attachment, terminal, clock=lambda: 101) == TerminalEnd("unknown")
    assert not terminal.output
    assert terminal.restored


def test_posix_terminal_restores_settings_on_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    module = "jeff.interfaces.cli.pty_terminal"
    calls: list[tuple[int, int] | tuple[int, int, object]] = []
    original = object()
    monkeypatch.setattr(f"{module}.os.isatty", lambda _fd: True)
    monkeypatch.setattr(f"{module}.termios.tcgetattr", lambda _fd: original)
    monkeypatch.setattr(f"{module}.tty.setraw", lambda fd, mode: calls.append((fd, mode)))
    monkeypatch.setattr(
        f"{module}.termios.tcsetattr", lambda fd, mode, state: calls.append((fd, mode, state))
    )
    with pytest.raises(OSError), PosixTerminal(3, 4).activate():
        raise OSError("synthetic failure")
    assert len(calls) == 2
    assert calls[-1][0] == 3 and calls[-1][-1] is original


def test_opt_in_command_attaches_exact_scope_and_returns_confirmed_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = (uuid4(), uuid4(), uuid4())
    requests: list[tuple[UUID, ...]] = []
    terminal = FakeAttachment()

    def attach(*scope: UUID) -> FakeAttachment:
        requests.append(scope)
        return terminal

    module = "jeff.interfaces.cli.pty_terminal"
    monkeypatch.setattr(f"{module}.os.isatty", lambda fd: True)
    monkeypatch.setattr(f"{module}.drive_terminal", lambda attachment, io: TerminalEnd("cancelled"))
    args = ["terminal-attach", *(str(item) for item in ids)]
    runner = CliRunner()
    disabled = runner.invoke(create_app(_unexpected_factory, _unexpected_factory), args)
    assert disabled.exit_code != 0 and not requests
    result = runner.invoke(
        create_app(_unexpected_factory, _unexpected_factory, pty_attach=attach), args
    )
    assert result.exit_code == 130 and requests == [ids]
    assert "owned container removal confirmed" in result.output


def test_reviewed_start_uses_one_bounded_explicit_file(tmp_path: Path) -> None:
    instance = uuid4()
    sent: list[tuple[UUID, bytes]] = []

    def start(actual: UUID, payload: bytes) -> dict[str, object]:
        sent.append((actual, payload))
        return {"outcome": "ready"}

    runner = CliRunner()
    app = create_app(_unexpected_factory, _unexpected_factory, pty_start=start)
    request = tmp_path / "reviewed.json"
    request.write_bytes(b"{}")
    alias = tmp_path / "alias.json"
    alias.symlink_to(request)
    for path in (alias, tmp_path / "missing.json"):
        assert runner.invoke(app, ["terminal-start", str(instance), str(path)]).exit_code == 1
    assert not sent
    result = runner.invoke(app, ["terminal-start", str(instance), str(request)])
    assert result.exit_code == 0 and sent == [(instance, b"{}")]
    assert result.output.strip() == '{"outcome":"ready"}'
