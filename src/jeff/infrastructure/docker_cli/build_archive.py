"""Bounded Docker archive transfer, separate from the metadata capture path."""

import os
import selectors
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path

from jeff.application.execution import DockerBackendFault

ARCHIVE_LIMIT = 258 * 1024 * 1024


def exchange_archive(
    argv: Sequence[str],
    *,
    cwd: Path,
    environment: dict[str, str],
    deadline: float,
    payload: bytes = b"",
    limit: int = ARCHIVE_LIMIT,
) -> bytes:
    if len(payload) > ARCHIVE_LIMIT or not 0 <= limit <= ARCHIVE_LIMIT:
        raise DockerBackendFault("docker_output_limit")
    if time.monotonic() >= deadline:
        raise DockerBackendFault("docker_timeout")
    output = bytearray()
    stderr_size = 0
    sent = 0
    ran = False
    try:
        with selectors.DefaultSelector() as selector:
            child = subprocess.Popen(
                argv,
                cwd=cwd,
                env=environment,
                close_fds=True,
                stdin=subprocess.PIPE if payload else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            ran = True
            try:
                assert child.stdout is not None and child.stderr is not None
                for pipe, kind in ((child.stdout, "out"), (child.stderr, "err")):
                    os.set_blocking(pipe.fileno(), False)
                    selector.register(pipe, selectors.EVENT_READ, kind)
                if child.stdin is not None:
                    os.set_blocking(child.stdin.fileno(), False)
                    selector.register(child.stdin, selectors.EVENT_WRITE, "in")
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise DockerBackendFault("docker_timeout")
                    for key, _ in selector.select(remaining):
                        try:
                            if key.data == "in":
                                sent += os.write(key.fd, memoryview(payload)[sent : sent + 65536])
                                if sent == len(payload):
                                    selector.unregister(key.fileobj)
                                    assert child.stdin is not None
                                    child.stdin.close()
                                continue
                            block = os.read(key.fd, 65536)
                        except BlockingIOError:
                            continue
                        if not block:
                            selector.unregister(key.fileobj)
                        elif key.data == "out":
                            if len(output) + len(block) > limit:
                                raise DockerBackendFault("docker_output_limit")
                            output.extend(block)
                        else:
                            stderr_size += len(block)
                            if stderr_size > 65536:
                                raise DockerBackendFault("docker_output_limit")
                if child.wait(timeout=max(0, deadline - time.monotonic())) or sent != len(payload):
                    raise DockerBackendFault("docker_command_failed")
            finally:
                try:
                    if child.poll() is None:
                        child.kill()  # Own CLI capture only, never a worker PID.
                        child.wait(timeout=1)
                except (OSError, subprocess.TimeoutExpired):
                    raise DockerBackendFault("docker_cleanup_unconfirmed") from None
                finally:
                    for remaining_pipe in (child.stdin, child.stdout, child.stderr):
                        if remaining_pipe is not None:
                            remaining_pipe.close()
    except subprocess.TimeoutExpired:
        raise DockerBackendFault("docker_timeout") from None
    except OSError:
        raise DockerBackendFault("docker_command_failed" if ran else "docker_unavailable") from None
    return bytes(output)
