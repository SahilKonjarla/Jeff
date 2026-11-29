from collections import deque
from contextlib import contextmanager
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from jeff.application.execution.pty_session import (
    PtyCancel,
    PtyGrant,
    PtyInput,
    PtyResize,
    PtySession,
)
from jeff.application.execution.pty_terminal import TerminalEnd, TerminalOutput
from jeff.interfaces.cli.app import create_app
from jeff.interfaces.cli.pty_terminal import PosixTerminal, drive_terminal


class FakeTerminal:
    def __init__(self, *reads):
        self.reads = deque(reads)
        self.output = []
        self.active = False
        self.restored = False

    @contextmanager
    def activate(self):
        self.active = True
        try:
            yield
        finally:
            self.active = False
            self.restored = True

    def read(self, *, limit):
        assert self.active
        if not self.reads:
            return None
        data = self.reads.popleft()
        assert data is None or len(data) <= limit
        return data

    def size(self):
        return 40, 120

    def write(self, text):
        assert self.active
        self.output.append(text)


class FakeAttachment:
    def __init__(self, events=(), *, ack="accepted", **grant_fields):
        grant = PtyGrant(job_manifest_digest="a" * 64, pty_backend_digest="b" * 64, **grant_fields)
        session = PtySession(
            session_id=uuid4(), owner_instance_id=uuid4(), job_id=uuid4(), grant=grant
        )
        self.session = session.admit(
            grant.digest, owner=session.owner_instance_id, job=session.job_id, now_ms=100
        )
        self.events = deque(events)
        self.requests = []
        self.ack = ack

    def submit(self, request, *, deadline_ms):
        assert deadline_ms == (5101 if isinstance(request.action, PtyCancel) else 601)
        self.session = self.session.accept(request, now_ms=101)
        self.requests.append(request)
        return self.ack

    def receive(self, *, deadline_ms):
        assert deadline_ms == 5101
        return self.events.popleft()


def test_render_input_resize_and_owned_cancel():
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


def test_uncertain_cancel_does_not_retry_or_claim_success():
    attachment = FakeAttachment(ack="unknown")
    terminal = FakeTerminal(b"\x03", b"\x03")
    assert drive_terminal(attachment, terminal, clock=lambda: 101) == TerminalEnd("unknown")
    assert [r.action for r in attachment.requests] == [PtyCancel()]
    assert terminal.restored


def test_input_and_resize_respect_remaining_budgets():
    attachment = FakeAttachment([None, TerminalEnd("exited", 0)], input_budget=3, resize_budget=0)
    terminal = FakeTerminal(b"hello\r", b"again\r")
    assert drive_terminal(attachment, terminal, clock=lambda: 101) == TerminalEnd("exited", 0)
    assert [r.action for r in attachment.requests] == [PtyInput(data=b"he\n")]
    assert terminal.restored


@pytest.mark.parametrize("text", ["\x1b[2J", "a" * 16385])
def test_invalid_output_is_never_displayed(text):
    attachment = FakeAttachment([TerminalOutput(text)], resize_budget=0)
    terminal = FakeTerminal()
    assert drive_terminal(attachment, terminal, clock=lambda: 101) == TerminalEnd("unknown")
    assert not terminal.output
    assert terminal.restored


def test_posix_terminal_restores_settings_on_exception(monkeypatch):
    module = "jeff.interfaces.cli.pty_terminal"
    calls = []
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


def test_opt_in_command_attaches_exact_scope_and_returns_confirmed_cancel(monkeypatch):
    ids = (uuid4(), uuid4(), uuid4())
    requests = []
    terminal = FakeAttachment()

    def attach(*scope):
        requests.append(scope)
        return terminal

    module = "jeff.interfaces.cli.pty_terminal"
    monkeypatch.setattr(f"{module}.os.isatty", lambda fd: True)
    monkeypatch.setattr(f"{module}.drive_terminal", lambda attachment, io: TerminalEnd("cancelled"))
    args = ["terminal-attach", *(str(item) for item in ids)]
    runner = CliRunner()
    disabled = runner.invoke(create_app(lambda: None, lambda: None), args)
    assert disabled.exit_code != 0 and not requests
    result = runner.invoke(create_app(lambda: None, lambda: None, pty_attach=attach), args)
    assert result.exit_code == 130 and requests == [ids]
    assert "owned container removal confirmed" in result.output


def test_reviewed_start_uses_one_bounded_explicit_file(tmp_path):
    instance = uuid4()
    sent = []

    def start(actual, payload):
        sent.append((actual, payload))
        return {"outcome": "ready"}

    runner = CliRunner()
    app = create_app(lambda: None, lambda: None, pty_start=start)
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
