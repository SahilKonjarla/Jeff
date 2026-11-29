"""Build the child handoff as relocatable Linux objects only; never link or execute."""

import hashlib
from pathlib import Path

import pytest

from test_guard_object_build import ROOT, compile_object, sections
from test_pty_child_policy import _ALLOW, _DENY, _evaluate

_SOURCE = ROOT / "src/jeff/infrastructure/runtime_execution/pty_child_linux.c"


@pytest.mark.parametrize(
    ("arch", "machine", "audit", "ioctl", "inherited_hash"),
    [
        (
            "aarch64",
            183,
            0xC00000B7,
            29,
            "cf66160cb6e8b0c792af7ebe6bbb9d41ea5732af1f6ef01af203d6e576373849",
        ),
        (
            "x86_64",
            62,
            0xC000003E,
            16,
            "8065cc245d98b80cee958a3add26b51335a7ec7d1804b052a8bc254e2977d973",
        ),
    ],
)
def test_child_object_contains_both_filters_and_fixed_fixture(
    tmp_path: Path, arch: str, machine: int, audit: int, ioctl: int, inherited_hash: str
) -> None:
    output = tmp_path / "pty-child.o"
    compile_object(_SOURCE, output, arch)
    actual, blobs = sections(output.read_bytes())
    assert actual == machine and blobs[".text"] and ".interp" not in blobs
    assert blobs[".jeff.pty.child"] == b"JPC1"
    assert hashlib.sha256(blobs[".jeff.guard.policy"]).hexdigest() == inherited_hash
    terminal = blobs[".jeff.pty.policy"]
    assert _evaluate(terminal, ioctl, audit, 0, 0x5413) == _ALLOW
    assert _evaluate(terminal, ioctl, audit, 0, 0x5414) == _DENY
    assert _evaluate(terminal, ioctl, audit, 1, 0x5413) == _DENY
    literals = b"".join(data for name, data in blobs.items() if name.startswith(".rodata"))
    for literal in (
        b"/usr/local/bin/python\0",
        b"/opt/jeff/pty_fixture.py\0",
        b"-I\0",
        b"-B\0",
        b"PATH=/usr/bin:/bin\0",
        b"HOME=/nonexistent\0",
        b"LC_ALL=C\0",
    ):
        assert literal in literals
    assert b"/bin/sh\0" not in literals
