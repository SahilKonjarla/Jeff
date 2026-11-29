"""Disposable Linux ARM64 PTY feasibility candidate. Not a Jeff production guard.

Run only in an explicitly approved isolated fixture. The mounted review is public
metadata; the controller sends the ephemeral bootstrap key over its private pipe.
"""

import errno
import fcntl
import hashlib
import hmac
import json
import os
import re
import selectors
import signal
import stat
import struct
import subprocess
import sys
import termios
import time
import tty
from pathlib import Path
from typing import Any
from uuid import UUID

_REVIEW = Path("/opt/jeff/pty_review.json")
_CHILD = "/opt/jeff/pty_child"
_FIXTURE = ("/usr/local/bin/python", "-I", "-B", "/opt/jeff/pty_fixture.py")
_FIXTURE_SHA256 = "3af185f123330ae410fa476cfcb9a642e4d63b1dd636a5e81feb0555e6658acc"
_FIXTURE_MAX_BYTES = 8192
_CHALLENGE = struct.Struct("!4s32s")
_HANDOFF = struct.Struct("!4s32s32s16s32s32s")
_HEADER = struct.Struct("!4sB16sIH")
_SIZE = struct.Struct("!HH")
_CANCELLED = False
_SAFE_OUTPUT = re.compile(
    rb"(?:pty fixture ready|bye|rows=[0-9]{1,2} columns=[0-9]{2,3}|echo: [ -~]{0,128})\n"
)
_SENSITIVE = re.compile(
    rb"(?i)password|passwd|secret|credential|token|authorization|bearer|api[-_ ]?key"
)


def _rejected_output_code(line: bytes | bytearray) -> str:
    """Classify known startup signatures without returning any line bytes."""
    if line == b"pty fixture ready\r\n":
        return "output_ready_crlf"
    if line in (b"Traceback (most recent call last):\n", b"Traceback (most recent call last):\r\n"):
        return "output_python_traceback"
    if line.startswith((b"Fatal Python error: ", b"Python path configuration:")):
        return "output_python_startup"
    if line.startswith((b"/usr/local/bin/python: can't open file ", b"python: can't open file ")):
        match = re.search(rb"\[Errno ([0-9]{1,3})\]", line)
        if match is not None:
            return {
                b"1": "output_python_file_not_permitted",
                b"2": "output_python_file_not_found",
                b"13": "output_python_file_permission_denied",
                b"20": "output_python_file_not_directory",
            }.get(match[1], "output_python_file_other")
        return "output_python_file"
    return "output_refused"


class Refused(Exception):
    pass


class TerminalRefused(Refused):
    def __init__(self, code: str) -> None:
        self.code = code


class FixtureNotReady(Refused):
    def __init__(self, child_exit: int) -> None:
        self.child_exit = child_exit


def canonical(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")


def _check_time(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if _CANCELLED:
        raise TerminalRefused("cancel_requested")
    if remaining <= 0:
        raise TerminalRefused("deadline_elapsed")
    return remaining


def _wait(fd: int, event: int, deadline: float) -> None:
    with selectors.DefaultSelector() as selector:
        selector.register(fd, event)
        while not selector.select(min(0.05, _check_time(deadline))):
            pass
    _check_time(deadline)


def _write(fd: int, payload: bytes, deadline: float) -> None:
    _wait(fd, selectors.EVENT_WRITE, deadline)
    if os.write(fd, payload) != len(payload):
        raise TerminalRefused("partial_write")


def _read_exact(fd: int, size: int, deadline: float) -> bytes:
    data = bytearray()
    while len(data) < size:
        _wait(fd, selectors.EVENT_READ, deadline)
        chunk = os.read(fd, size - len(data))
        if not chunk:
            raise Refused
        data.extend(chunk)
    return bytes(data)


def _read_review() -> tuple[dict[str, object], UUID, UUID, dict[str, object]]:
    fd = os.open(_REVIEW, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused
        encoded = source.read(8193)
    if len(encoded) > 8192:
        raise Refused
    value = json.loads(encoded)
    if not isinstance(value, dict) or set(value) != {"approval", "claim_id"}:
        raise Refused
    envelope, claim = value["approval"], UUID(value["claim_id"])
    if (
        not isinstance(envelope, dict)
        or set(envelope)
        != {
            "action",
            "approval_id",
            "owner_id",
            "job_id",
            "session_id",
            "grant",
        }
        or envelope["action"] != "interactive_pty_v1"
    ):
        raise Refused
    for name in ("approval_id", "owner_id", "job_id", "session_id"):
        if str(UUID(envelope[name])) != envelope[name]:
            raise Refused
    grant = envelope["grant"]
    bounds = {
        "input_budget": (1, 4096),
        "resize_budget": (0, 32),
        "lifetime_ms": (1000, 60000),
        "rows": (2, 80),
        "columns": (10, 240),
    }
    if (
        not isinstance(grant, dict)
        or set(grant)
        != set(bounds)
        | {
            "argv",
            "job_manifest_digest",
            "pty_backend_digest",
        }
        or grant["argv"] != list(_FIXTURE)
    ):
        raise Refused
    for name, (low, high) in bounds.items():
        if type(grant[name]) is not int or not low <= grant[name] <= high:
            raise Refused
    for name in ("job_manifest_digest", "pty_backend_digest"):
        if not isinstance(grant[name], str) or re.fullmatch("[0-9a-f]{64}", grant[name]) is None:
            raise Refused
    return envelope, claim, UUID(envelope["session_id"]), grant


def _preflight_fixture() -> None:
    """Check the exact mounted bytes as the non-root guard, before child filters."""
    fd = os.open(_FIXTURE[-1], os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        facts = os.fstat(fd)
        if not stat.S_ISREG(facts.st_mode) or not 0 < facts.st_size <= _FIXTURE_MAX_BYTES:
            raise Refused
        data = source.read(_FIXTURE_MAX_BYTES + 1)
        if len(data) != facts.st_size or hashlib.sha256(data).hexdigest() != _FIXTURE_SHA256:
            raise Refused


def _bootstrap(envelope: dict[str, object], claim: UUID, deadline: float) -> None:
    challenge = os.urandom(32)
    _write(2, _CHALLENGE.pack(b"JPQ1", challenge), deadline)
    magic, key, review, observed_claim, echoed, tag = _HANDOFF.unpack(
        _read_exact(0, _HANDOFF.size, deadline)
    )
    if (
        magic != b"JPH1"
        or not any(key)
        or observed_claim != claim.bytes
        or not hmac.compare_digest(echoed, challenge)
        or not hmac.compare_digest(review, hashlib.sha256(canonical(envelope)).digest())
    ):
        raise Refused
    payload = canonical(
        {
            "kind": "interactive_claim_v1",
            "approval_digest": review.hex(),
            "claim_id": str(claim),
            "guest_challenge": challenge.hex(),
        }
    )
    if not hmac.compare_digest(
        tag, hmac.digest(key, b"jeff.interactive-claim.v1\0" + payload, "sha256")
    ):
        raise Refused


def _terminal_stage(
    master: int,
    child: subprocess.Popen[bytes],
    session: UUID,
    grant: dict[str, Any],
    deadline: float,
) -> int:
    sequence = input_bytes = resizes = output_bytes = 0
    incoming, line = bytearray(), bytearray()
    needed = _HEADER.size
    drained = False
    control_open = True
    fixture_ready = False
    with selectors.DefaultSelector() as poller:
        poller.register(0, selectors.EVENT_READ)
        poller.register(master, selectors.EVENT_READ)
        while True:
            remaining = _check_time(deadline)
            exited = child.poll()
            if (drained or exited is not None) and control_open:
                poller.unregister(0)
                control_open = False
            if exited is not None and drained:
                if not fixture_ready:
                    raise FixtureNotReady(exited)
                if incoming or line or not 0 <= exited <= 255:
                    raise TerminalRefused("incomplete_exit")
                return exited
            for ready, _ in poller.select(min(0.05, remaining)):
                _check_time(deadline)
                if ready.fd == master:
                    try:
                        data = os.read(master, 1024)
                    except BlockingIOError:
                        continue
                    except OSError as error:
                        if error.errno != errno.EIO:
                            raise
                        data = b""
                    if not data:
                        poller.unregister(master)
                        drained = True
                        continue
                    output_bytes += len(data)
                    if output_bytes > 16384:
                        raise TerminalRefused("output_budget")
                    for byte in data:
                        line.append(byte)
                        if len(line) > 160:
                            raise TerminalRefused("output_line_limit")
                        if byte == 10:
                            if _SAFE_OUTPUT.fullmatch(line) is None or _SENSITIVE.search(line):
                                raise TerminalRefused(_rejected_output_code(line))
                            if not fixture_ready and line != b"pty fixture ready\n":
                                raise TerminalRefused("ready_missing")
                            _write(1, bytes(line), deadline)
                            fixture_ready = True
                            line.clear()
                elif exited is None and not drained:
                    chunk = os.read(0, needed - len(incoming))
                    if not chunk:
                        raise TerminalRefused("input_truncated" if incoming else "input_eof")
                    incoming.extend(chunk)
                    if len(incoming) != needed:
                        continue
                    magic, kind, sid, next_sequence, length = _HEADER.unpack_from(incoming)
                    if (
                        magic != b"JPT1"
                        or sid != session.bytes
                        or next_sequence != sequence + 1
                        or not ((kind == 1 and 1 <= length <= 128) or (kind == 2 and length == 4))
                    ):
                        raise TerminalRefused("frame_refused")
                    if needed == _HEADER.size:
                        needed += length
                        continue
                    sequence = next_sequence
                    payload = bytes(incoming[_HEADER.size :])
                    incoming.clear()
                    needed = _HEADER.size
                    if kind == 1:
                        input_bytes += length
                        if input_bytes > grant["input_budget"] or any(
                            byte != 10 and not 32 <= byte <= 126 for byte in payload
                        ):
                            raise TerminalRefused("input_refused")
                        _write(master, payload, deadline)
                    else:
                        rows, columns = _SIZE.unpack(payload)
                        resizes += 1
                        if resizes > grant["resize_budget"] or not (
                            2 <= rows <= 80 and 10 <= columns <= 240
                        ):
                            raise TerminalRefused("resize_refused")
                        termios.tcsetwinsize(master, (rows, columns))


def _cancel(*_: object) -> None:
    global _CANCELLED
    _CANCELLED = True


def main() -> int:
    # The candidate must not be run directly on the host or as a privileged guest.
    if (
        sys.platform != "linux"
        or os.uname().machine != "aarch64"
        or os.getpid() != 1
        or os.getuid() == 0
    ):
        return 125
    child = None
    master = slave = None
    outcome, status = "unknown", 125
    failure_stage = "stdio"
    failure_code: str | None = None
    child_exit: int | None = None
    try:
        pipes: set[tuple[int, int]] = set()
        for fd, mode in ((0, os.O_RDONLY), (1, os.O_WRONLY), (2, os.O_WRONLY)):
            info = os.fstat(fd)
            if (
                not stat.S_ISFIFO(info.st_mode)
                or fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE != mode
                or (info.st_dev, info.st_ino) in pipes
            ):
                raise Refused
            pipes.add((info.st_dev, info.st_ino))
        for fd in (0, 1, 2):
            os.set_blocking(fd, False)
        signal.signal(signal.SIGTERM, _cancel)
        failure_stage = "review"
        envelope, claim, session, grant = _read_review()
        failure_stage = "handoff"
        _bootstrap(envelope, claim, time.monotonic() + 5)
        deadline = time.monotonic() + grant["lifetime_ms"] / 1000
        failure_stage = "fixture_preflight"
        _preflight_fixture()
        _check_time(deadline)
        failure_stage = "pty_allocation"
        master, slave = os.openpty()
        failure_stage = "pty_configuration"
        tty.setraw(slave, termios.TCSANOW)
        termios.tcsetwinsize(slave, (grant["rows"], grant["columns"]))
        os.set_blocking(master, False)
        _check_time(deadline)
        failure_stage = "child_launch"
        child = subprocess.Popen(
            (_CHILD, str(slave)),
            close_fds=True,
            pass_fds=(slave,),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            cwd="/",
        )
        os.close(slave)
        slave = None
        failure_stage = "terminal_exchange"
        status = _terminal_stage(master, child, session, grant, deadline)
        outcome = "exited"
    except FixtureNotReady as error:
        failure_stage = "fixture_not_ready"
        child_exit = error.child_exit
    except TerminalRefused as error:
        failure_code = error.code
    except OSError as error:
        failure_code = {
            errno.EPERM: "operation_not_permitted",
            errno.EACCES: "permission_denied",
            errno.ENOENT: "not_found",
            errno.EIO: "io_error",
            errno.EAGAIN: "would_block",
        }.get(error.errno, "other_os_error")
    except (ValueError, TypeError, KeyError, Refused):
        failure_code = "refused"
    finally:
        if child is not None and child.poll() is None:
            try:
                child.kill()  # Exact child handle; never a discovered PID or container name.
                child.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                outcome, status = "unknown", 125
        for descriptor in (slave, master):
            if descriptor is not None:
                os.close(descriptor)
        try:
            terminal = {"kind": "candidate_end", "outcome": outcome, "exit_code": status}
            if outcome == "unknown":
                terminal["failure_stage"] = failure_stage
                if failure_code is not None:
                    terminal["failure_code"] = failure_code
                if child_exit is not None:
                    terminal["child_exit"] = child_exit
            os.write(2, canonical(terminal) + b"\n")
        except OSError:
            pass
    return status


if __name__ == "__main__":
    raise SystemExit(main())
