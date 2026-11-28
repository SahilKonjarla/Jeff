"""Guest PTY allocation and failure cleanup without opening real descriptors."""

from types import SimpleNamespace
from uuid import UUID

import pytest

from jeff.application.execution.pty_frames import PtyFrameFault
from jeff.infrastructure.runtime_execution import pty_allocation

from test_pty_session import _admit, _pending


@pytest.mark.parametrize("fault", [None, "inactive", "platform", "size", "master", "body"])
def test_pty_pair_setup_and_ownership(monkeypatch: pytest.MonkeyPatch, fault: str | None) -> None:
    session = _pending()
    if fault != "inactive":
        session = _admit(session)
    calls: list[tuple[object, ...]] = []

    def openpty() -> tuple[int, int]:
        calls.append(("open",))
        return 8, 9

    def size(fd: int, dimensions: tuple[int, int]) -> None:
        calls.append(("size", fd, dimensions))
        if fault == "size":
            raise OSError("synthetic resize failure")

    class Master:
        def __init__(self, fd: int, binding: tuple[UUID, UUID, UUID]) -> None:
            calls.append(("adopt", fd, binding))
            if fault == "master":
                raise OSError("synthetic master refusal")

        def close(self) -> None:
            calls.append(("close-master",))

    monkeypatch.setattr(pty_allocation, "sys", SimpleNamespace(
        platform="darwin" if fault == "platform" else "linux",
    ))
    monkeypatch.setattr(pty_allocation, "os", SimpleNamespace(
        openpty=openpty,
        close=lambda fd: calls.append(("close", fd)),
        set_blocking=lambda fd, value: calls.append(("blocking", fd, value)),
        set_inheritable=lambda fd, value: calls.append(("inheritable", fd, value)),
    ))
    monkeypatch.setattr(pty_allocation, "tty", SimpleNamespace(
        setraw=lambda fd, when: calls.append(("raw", fd, when)),
    ))
    monkeypatch.setattr(pty_allocation, "termios", SimpleNamespace(TCSANOW=0, tcsetwinsize=size))
    monkeypatch.setattr(pty_allocation, "GuestPtyMaster", Master)

    if fault in ("inactive", "platform"):
        with pytest.raises(PtyFrameFault, match="admitted Linux session"):
            with pty_allocation.allocate_guest_pty(session):
                pytest.fail("Must not allocate")
        assert not calls
        return

    setup = [
        ("open",), ("inheritable", 8, False), ("inheritable", 9, False),
        ("raw", 9, 0), ("size", 9, (24, 80)),
    ]
    if fault != "size":
        setup += [("blocking", 8, False), ("adopt", 8, (
            session.owner_instance_id, session.job_id, session.session_id,
        ))]
    if fault in ("size", "master", "body"):
        with pytest.raises(OSError, match="synthetic"):
            with pty_allocation.allocate_guest_pty(session) as pair:
                assert fault == "body" and pair.slave_fd == 9
                assert calls == setup + [("close", 8)]
                raise OSError("synthetic failure before child launch")
        suffix = [("close-master",), ("close", 9)] if fault == "body" else [("close", 9)]
        assert calls == setup + [("close", 8)] + suffix
        return

    with pty_allocation.allocate_guest_pty(session) as pair:
        assert isinstance(pair.master, Master) and pair.slave_fd == 9
        assert calls == setup + [("close", 8)]
        pair.close_slave()
        pair.close_slave()
        with pytest.raises(PtyFrameFault, match="slave is closed"):
            _ = pair.slave_fd
    assert calls == setup + [("close", 8), ("close", 9), ("close-master",)]
