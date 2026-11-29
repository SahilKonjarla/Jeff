"""Compile-only Linux PTY filter verification; never load it into the kernel."""

import struct
from pathlib import Path

import pytest
from test_guard_object_build import ROOT, compile_object, sections

_POLICY = ROOT / "src/jeff/infrastructure/runtime_execution/pty_child_policy.h"
_ALLOW = 0x7FFF0000
_DENY = 0x00050019  # SECCOMP_RET_ERRNO | ENOTTY
_KILL = 0x80000000


def _evaluate(policy: bytes, syscall: int, arch: int, fd: int = 0, request: int = 0) -> int:
    words = {
        0: syscall,
        4: arch,
        16: fd & 0xFFFFFFFF,
        20: fd >> 32,
        24: request & 0xFFFFFFFF,
        28: request >> 32,
    }
    instructions = tuple(struct.iter_unpack("<HBBI", policy))
    pc, acc = 0, 0
    for _ in instructions:
        code, yes, no, data = instructions[pc]
        pc += 1
        if code == 0x20:
            acc = words[data]
        elif code == 0x15:
            pc += yes if acc == data else no
        elif code == 0x45:
            pc += yes if acc & data else no
        elif code == 0x06:
            assert isinstance(data, int)
            return data
        else:
            pytest.fail("Unexpected cBPF instruction")
    pytest.fail("Policy did not terminate")


@pytest.mark.parametrize(
    ("arch", "machine", "audit", "ioctl", "read"),
    [("aarch64", 183, 0xC00000B7, 29, 63), ("x86_64", 62, 0xC000003E, 16, 0)],
)
def test_emitted_policy_only_permits_stdin_size_query(
    tmp_path: Path, arch: str, machine: int, audit: int, ioctl: int, read: int
) -> None:
    source, output = tmp_path / "policy.c", tmp_path / "policy.o"
    source.write_text(f'#include "{_POLICY}"\n')
    compile_object(source, output, arch)
    actual, blobs = sections(output.read_bytes())
    assert actual == machine and ".interp" not in blobs
    policy = blobs[".jeff.pty.policy"]
    assert len(policy) == 21 * 8
    assert _evaluate(policy, ioctl, audit, 0, 0x5413) == _ALLOW  # TIOCGWINSZ
    for fd in (1, 2, 3, 0x100000000, 0xFFFFFFFFFFFFFFFF):
        assert _evaluate(policy, ioctl, audit, fd, 0x5413) == _DENY
    for request in (0, 0x5401, 0x5414, 0x5412, 0x5421, 0x100005413):
        assert _evaluate(policy, ioctl, audit, 0, request) == _DENY
    assert _evaluate(policy, ioctl, 0, 0, 0x5413) == _KILL
    assert _evaluate(policy, ioctl | 0x40000000, audit, 0, 0x5413) == _KILL
    assert _evaluate(policy, read, audit) == _ALLOW  # Existing filters still govern reads.
    assert blobs[".jeff.guard.policy"]  # The original filter remains a distinct section.
