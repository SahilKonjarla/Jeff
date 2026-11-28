"""Linux PTY master operations with fake descriptors; no device I/O."""

import stat
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from jeff.infrastructure.runtime_execution import pty_bridge


class FakeDescriptors:
    def __init__(self) -> None:
        self.mode = stat.S_IFCHR | 0o600
        self.blocking = False
        self.index = 4
        self.written: list[tuple[int, bytes]] = []
        self.sizes: list[tuple[int, tuple[int, int]]] = []
        self.closed: list[int] = []
        self.duplicates: list[int] = []

    def dup(self, fd: int) -> int:
        self.duplicates.append(fd)
        return 17

    def fstat(self, fd: int) -> SimpleNamespace:
        assert fd == 17
        return SimpleNamespace(st_mode=self.mode, st_dev=1, st_ino=2, st_rdev=3)

    def get_blocking(self, fd: int) -> bool:
        assert fd == 17
        return self.blocking

    def write(self, fd: int, data: bytes) -> int:
        self.written.append((fd, data))
        return len(data) - 1

    def tcsetwinsize(self, fd: int, size: tuple[int, int]) -> None:
        self.sizes.append((fd, size))

    def close(self, fd: int) -> None:
        self.closed.append(fd)


@pytest.fixture
def descriptors(monkeypatch: pytest.MonkeyPatch) -> FakeDescriptors:
    fake = FakeDescriptors()
    monkeypatch.setattr(pty_bridge, "os", fake)
    monkeypatch.setattr(pty_bridge, "termios", fake)
    monkeypatch.setattr(pty_bridge, "sys", SimpleNamespace(platform="linux"))

    def ioctl(fd: int, command: int, buffer: bytes) -> bytes:
        assert fd == 17 and command == 0x80045430 and buffer == b"\0" * 4
        if fake.index < 0:
            raise OSError("not a PTY master")
        return pty_bridge._PTY_NUMBER.pack(fake.index)

    monkeypatch.setattr(pty_bridge, "fcntl", SimpleNamespace(ioctl=ioctl))
    return fake


def test_master_uses_only_owned_duplicate_and_does_not_retry(descriptors: FakeDescriptors) -> None:
    binding = uuid4(), uuid4(), uuid4()
    master = pty_bridge.GuestPtyMaster(8, binding)
    assert master.binding == binding and descriptors.duplicates == [8]
    assert master.write_input(b"hello\n") == 5
    master.resize(24, 80)
    with pytest.raises(ValidationError):
        master.write_input(b"\x1b[A")
    with pytest.raises(ValidationError):
        master.resize(0, 80)
    descriptors.blocking = True
    with pytest.raises(OSError, match="nonblocking"):
        master.write_input(b"x")
    master.close()
    master.close()
    assert descriptors.written == [(17, b"hello\n")]
    assert descriptors.sizes == [(17, (24, 80))]
    assert descriptors.closed == [17]
    with pytest.raises(OSError, match="closed"):
        master.binding


@pytest.mark.parametrize("fault", ["regular", "blocking", "slave", "platform"])
def test_refused_descriptor_closes_only_the_duplicate(
    descriptors: FakeDescriptors, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    if fault == "regular":
        descriptors.mode = stat.S_IFREG | 0o600
    elif fault == "blocking":
        descriptors.blocking = True
    elif fault == "slave":
        descriptors.index = -1
    else:
        monkeypatch.setattr(pty_bridge, "sys", SimpleNamespace(platform="darwin"))
    with pytest.raises(OSError):
        pty_bridge.GuestPtyMaster(8, (uuid4(), uuid4(), uuid4()))
    assert descriptors.closed == [17] and not descriptors.written and not descriptors.sizes


def test_replaced_descriptor_cannot_be_written_resized_or_closed(descriptors: FakeDescriptors) -> None:
    master = pty_bridge.GuestPtyMaster(8, (uuid4(), uuid4(), uuid4()))
    descriptors.index = 5
    with pytest.raises(OSError, match="changed"):
        master.write_input(b"x")
    with pytest.raises(OSError, match="changed"):
        master.resize(24, 80)
    with pytest.raises(OSError, match="changed"):
        master.close()
    assert not descriptors.written and not descriptors.sizes and not descriptors.closed
