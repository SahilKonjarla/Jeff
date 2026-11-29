"""Boot the isolated BuildKit guest and confirm its ordered console milestones."""

import re
import subprocess
import time
from pathlib import Path

from jeff.application.compose_lifecycle import BuildFailureStage
from jeff.application.compose_service_build import BuildStageFault
from jeff.application.execution import DockerBackendFault

_CPUS, _MEMORY = 2, 3072
_MARKERS = (b"JEFF_BK_OFFLINE", b"JEFF_BK_WORKER_READY", b"JEFF_BK_BUILD_OK")


def _boot(directory: Path, end: float) -> None:
    """Run the pinned guest with a serial log and an output disk, not a host share."""
    console = directory / "console.log"
    if time.monotonic() >= end:
        raise DockerBackendFault("docker_timeout")
    # Deliberately no virtio-net, virtio-fs, vsock, REST endpoint or host device.
    argv = (
        "/usr/bin/arch",
        "-arm64",
        str(directory / "vfkit"),
        "--cpus",
        str(_CPUS),
        "--memory",
        str(_MEMORY),
        "--bootloader",
        f"linux,kernel={directory}/Image,initrd={directory}/initrd,"
        'cmdline="console=hvc0 rdinit=/init"',
        "--device",
        f"virtio-serial,logFilePath={console}",
        "--device",
        f"virtio-blk,path={directory}/result.raw",
        "--device",
        "virtio-rng",
    )
    process = subprocess.Popen(
        argv,
        cwd=directory,
        env={"HOME": str(directory), "PATH": "/usr/bin:/bin", "LC_ALL": "C"},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        cap = min(end, time.monotonic() + 100)
        while process.poll() is None and time.monotonic() < cap:
            if console.exists() and console.stat().st_size > 2 * 1024 * 1024:
                raise DockerBackendFault("docker_output_limit")
            time.sleep(0.025)
        if not console.exists():
            raise BuildStageFault("vm_boot")
        with console.open("rb") as stream:
            serial = stream.read(2 * 1024 * 1024 + 1)
        markers = tuple(
            match.rstrip(b"\r")
            for match in re.findall(
                rb"(?m)^JEFF_BK_(?:OFFLINE|WORKER_READY|BUILD_OK|FAIL:[a-z]+)\r?$",
                serial,
            )
        )
        if (
            process.poll() != 0
            or time.monotonic() >= end
            or len(serial) > 2 * 1024 * 1024
            or markers != _MARKERS
        ):
            stages: dict[bytes, BuildFailureStage] = {
                b"mounts": "guest_setup",
                b"offline": "guest_setup",
                b"disk": "guest_setup",
                b"base": "guest_setup",
                b"worker": "guest_worker",
                b"build": "guest_build",
                b"export": "guest_export",
            }
            for marker in markers:
                if marker.startswith(b"JEFF_BK_FAIL:"):
                    raise BuildStageFault(
                        stages.get(marker.removeprefix(b"JEFF_BK_FAIL:"), "vm_boot")
                    )
            inferred: BuildFailureStage = (
                "guest_export"
                if _MARKERS[2] in markers
                else "guest_build"
                if _MARKERS[1] in markers
                else "guest_worker"
                if _MARKERS[0] in markers
                else "vm_boot"
            )
            raise BuildStageFault(inferred)
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
