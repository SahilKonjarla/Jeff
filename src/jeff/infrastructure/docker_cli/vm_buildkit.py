"""Fixed ARM64 BuildKit VM: pinned inputs, no network devices, OCI archive only."""

import gzip
import hashlib
import io
import json
import os
import re
import shlex
import stat
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from jeff.application.compose_lifecycle import (
    BuildFailureStage,
    BuiltServiceImage,
    ServiceBuild,
    ServiceStart,
)
from jeff.application.compose_service_build import BuildStageFault, FixtureBuildAdapter
from jeff.application.execution import DockerBackendFault
from jeff.domain.execution import fingerprint

from .build_archive import ARCHIVE_LIMIT, exchange_archive
from .buildkit_transport import _layout
from .metadata import _Image, _json
from .offline_buildkit import _build_argv
from .service_build import VerifiedLocalBase, verify_image_layout
from .transport import _DockerCLI, _safe_ancestors, _signature

_PINS = {
    "vfkit": (66431936, "0ed83fc8ca7aa708598835480dba1362406aa7cd1dab3b27464eb76327d9652d"),
    "Image": (36306944, "acb635444e1e736363865c903225e739010ad79e1db51caa17b8f6aa363124a6"),
    "initramfs-virt": (9909747, "b571d07f3aec7c9b75ba184da3e7bccc15dfb36ef2c5e8aee4bed92d5becf0ae"),
    "buildctl": (32919848, "cb57dfdc462d2d2ea1ca2f6b81b801520582ba536513228eb0e5213244626814"),
    "buildkitd": (75655996, "b26e07e38e071c29896830376bcf6c939781f4dcf3d90eff10208b5ed4436566"),
    "buildkit-runc": (13331168, "00f9fe709e81e7e16873d3dfa590be4f2193b015b2891b0bed9898c14be79547"),
}
_CPUS, _MEMORY, _OFFSET = 2, 3072, 1048576
_MARKERS = (b"JEFF_BK_OFFLINE", b"JEFF_BK_WORKER_READY", b"JEFF_BK_BUILD_OK")
_GUEST_INIT = r"""#!/usr/bin/busybox sh
set -eu
export PATH=/usr/bin:/usr/sbin:/bin:/sbin HOME=/root
B=/usr/bin/busybox
stage=mounts
fail() { printf 'JEFF_BK_FAIL:%s\n' "$stage"; "$B" poweroff -f; }
trap fail EXIT
"$B" mkdir -p /proc /sys /dev /run /tmp /root
"$B" mount -t proc proc /proc
"$B" mount -t sysfs sysfs /sys
"$B" mount -t devtmpfs devtmpfs /dev
"$B" mkdir -p /dev/pts /sys/fs/cgroup /run/buildkit
"$B" mount -t devpts devpts /dev/pts
"$B" mount -t cgroup2 cgroup2 /sys/fs/cgroup
stage=offline
for interface in /sys/class/net/*; do [ "$interface" = /sys/class/net/lo ] || exit 1; done
[ ! -S /var/run/docker.sock ]
printf 'JEFF_BK_OFFLINE\n'
stage=disk
"$B" modprobe virtio_mmio || true
"$B" modprobe virtio_blk || true
for n in 1 2 3 4 5; do [ ! -b /dev/vda ] || break; "$B" sleep 1; done
[ -b /dev/vda ]
stage=base
"$B" mkdir -p /jeff-build/base /jeff-build/context
"$B" tar -xf /proof/base.tar -C /jeff-build/base
"$B" rm /proof/base.tar
"$B" tar -xf /proof/context.tar -C /jeff-build/context
stage=worker
/usr/bin/buildkitd --addr unix:///run/buildkit/buildkitd.sock --root /jeff-build/state \
  --oci-worker=true --containerd-worker=false --oci-worker-snapshotter=native \
  --oci-worker-net=host --oci-worker-binary=/usr/bin/buildkit-runc >/proof/buildkit.log 2>&1 &
worker=$!
for n in 1 2 3 4 5 6 7 8 9 10; do
    if "$B" timeout 1 /usr/bin/buildctl --addr unix:///run/buildkit/buildkitd.sock debug workers >/proof/workers 2>&1; then break; fi
    "$B" kill -0 "$worker"
    "$B" sleep 1
done
"$B" timeout 2 /usr/bin/buildctl --addr unix:///run/buildkit/buildkitd.sock debug workers >/proof/workers 2>&1
printf 'JEFF_BK_WORKER_READY\n'
stage=build
"$B" timeout 45 BUILD_COMMAND >/proof/build.log 2>&1
stage=export
size=$("$B" wc -c </jeff-build/result.tar)
[ "$size" -gt 0 ] && [ "$size" -le 270532608 ]
"$B" dd if=/jeff-build/result.tar of=/dev/vda bs=1048576 seek=1 conv=notrunc 2>/dev/null
printf '%s\n' "$size" | "$B" dd of=/dev/vda bs=512 conv=sync,notrunc 2>/dev/null
"$B" sync
printf 'JEFF_BK_BUILD_OK\n'
trap - EXIT
"$B" poweroff -f
"""


def _budget(end: float) -> None:
    if time.monotonic() >= end:
        raise DockerBackendFault("docker_timeout")


def _refused() -> DockerBackendFault:
    return DockerBackendFault("docker_unsafe_configuration")


@contextmanager
def _failure_at(stage: BuildFailureStage) -> Iterator[None]:
    try:
        yield
    except BuildStageFault:
        raise
    except (
        DockerBackendFault,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        tarfile.TarError,
        subprocess.SubprocessError,
    ):
        raise BuildStageFault(stage) from None


def _artifact(root: Path, name: str, end: float, *, retain: bool = False) -> bytes:
    _budget(end)
    size, sha = _PINS[name]
    path = root / name
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid not in (0, os.geteuid())
            or before.st_nlink != 1
            or before.st_mode & 0o022
            or before.st_size != size
            or (name == "vfkit" and not before.st_mode & 0o100)
        ):
            raise _refused()
        digest = hashlib.sha256()
        data = bytearray()
        remaining = size
        while remaining:
            _budget(end)
            block = stream.read(min(remaining, 1024 * 1024))
            if not block:
                raise _refused()
            remaining -= len(block)
            digest.update(block)
            if retain:
                data.extend(block)
        if (
            digest.hexdigest() != sha
            or _signature(before) != _signature(os.fstat(fd))
            or (_signature(before) != _signature(path.lstat()))
        ):
            raise _refused()
        return bytes(data)


def _stage(
    directory: Path,
    artifacts: Path,
    base: VerifiedLocalBase,
    action: ServiceBuild,
    context: bytes,
    end: float,
) -> None:
    for name in ("vfkit", "Image"):
        with (directory / name).open("xb") as file:
            file.write(_artifact(artifacts, name, end, retain=True))
            if name == "vfkit":
                os.fchmod(file.fileno(), 0o500)
    tar = io.BytesIO()
    with tarfile.open(fileobj=tar, mode="w", format=tarfile.USTAR_FORMAT) as packed:
        for path, data in sorted(base.files.items()):
            member = tarfile.TarInfo(path)
            member.size, member.mode = len(data), 0o400
            packed.addfile(member, io.BytesIO(data))
    init = _GUEST_INIT.replace(
        "BUILD_COMMAND",
        shlex.join(
            _build_argv(action.platform, base.manifest_digest, no_cache=action.no_cache),
        ),
    ).encode()
    with (directory / "initrd").open("xb") as file:
        file.write(_artifact(artifacts, "initramfs-virt", end, retain=True))
        with gzip.GzipFile(fileobj=file, mode="wb", mtime=0, compresslevel=1) as cpio:
            position, serial = 0, 0

            def entry(name: str, mode: int, content: bytes = b"") -> None:
                nonlocal position, serial
                _budget(end)
                label = name.encode() + b"\0"
                serial += 1
                fields = (serial, mode, 0, 0, 1, 0, len(content), 0, 0, 0, 0, len(label), 0)
                header = b"070701" + "".join(f"{value:08x}" for value in fields).encode()
                for part in (header + label, content):
                    cpio.write(part)
                    position += len(part)
                    pad = -position % 4
                    cpio.write(bytes(pad))
                    position += pad

            entry("init", stat.S_IFREG | 0o755, init)
            entry("proof", stat.S_IFDIR | 0o700)
            entry("proof/base.tar", stat.S_IFREG | 0o400, tar.getvalue())
            entry("proof/context.tar", stat.S_IFREG | 0o400, context)
            for name in ("buildctl", "buildkitd", "buildkit-runc"):
                entry(
                    "usr/bin/" + name,
                    stat.S_IFREG | 0o500,
                    _artifact(artifacts, name, end, retain=True),
                )
            entry("TRAILER!!!", 0)
    with (directory / "result.raw").open("xb") as out:
        out.truncate(_OFFSET + ARCHIVE_LIMIT)


def _boot(directory: Path, end: float) -> None:
    """Run the pinned guest with a serial log and an output disk, not a host share."""
    console = directory / "console.log"
    _budget(end)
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
        f'linux,kernel={directory}/Image,initrd={directory}/initrd,cmdline="console=hvc0 rdinit=/init"',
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


def _verified_result(
    directory: Path, source: bytes, action: ServiceBuild, end: float
) -> tuple[BuiltServiceImage, bytes]:
    with (directory / "result.raw").open("rb") as stream:
        header = stream.read(512).rstrip(b"\0")
        if re.fullmatch(rb"[0-9]{1,9}\n", header) is None or not 0 < int(header) <= ARCHIVE_LIMIT:
            raise _refused()
        stream.seek(_OFFSET)
        result = stream.read(int(header))
        if len(result) != int(header):
            raise _refused()
    layout, identity = verify_image_layout(
        _layout(result, docker_save=False, deadline=end), platform=action.platform, deadline=end
    )

    def blob(digest: str) -> bytes:
        return layout.files["blobs/sha256/" + digest.removeprefix("sha256:")]

    manifest = json.loads(blob(layout.manifest_digest))
    config = json.loads(blob(identity))["config"]
    if (
        identity == action.base_image_id
        or config.get("Entrypoint") != ["/usr/local/bin/python", "-I", "-B", "/app/service.py"]
        or config.get("Cmd") != ["--host", "0.0.0.0", "--port", "8000"]
    ):
        raise _refused()
    with tarfile.open(
        fileobj=io.BytesIO(blob(manifest["layers"][-1]["digest"])), mode="r:*"
    ) as layer:
        output = [member for member in layer if member.name.lstrip("./") == "app/service.py"]
        if len(output) != 1 or not output[0].isfile() or output[0].size != len(source):
            raise _refused()
        payload = layer.extractfile(output[0])
        if payload is None or payload.read() != source:
            raise _refused()
    _budget(end)
    return BuiltServiceImage(
        image_id=identity, platform=action.platform, manifest_digest=layout.manifest_digest
    ), result


class VerifiedVMBuildKit:
    """Configured worker for exactly one fixture. Never tags or imports into Docker."""

    def __init__(
        self, cli: _DockerCLI, start: ServiceStart, source: bytes, artifacts: Path
    ) -> None:
        if start.platform != "linux/arm64" or any(c in str(cli.home) for c in ',"\n\r'):
            raise _refused()
        self._cli, self._source, self._artifacts = cli, source, artifacts
        self._adapter = FixtureBuildAdapter(
            start,
            source,
            worker_digest=fingerprint(
                {
                    "kind": "offline_arm64_vm_v1",
                    "pins": _PINS,
                    "init": _GUEST_INIT,
                    "cpu": _CPUS,
                    "memory": _MEMORY,
                    "archive_limit": ARCHIVE_LIMIT,
                    "devices": ["file_serial", "owned_result_disk", "rng"],
                    "build_args": _build_argv("linux/arm64", "sha256:" + "0" * 64, no_cache=True),
                }
            ),
            local_builder=self,
        )

    def manifest(self, *, no_cache: bool = False) -> ServiceBuild:
        return self._adapter.manifest(no_cache=no_cache)

    def _engine(self, action: ServiceBuild, anchor: tuple[int, ...], deadline: float) -> None:
        endpoint = action.target.endpoint
        value = _json(
            self._cli._control(
                ("info", "--format", "{{json .ID}}"), endpoint=endpoint, deadline=deadline
            )
        )
        if value != action.target.engine_id or self._cli._socket(endpoint) != anchor:
            raise DockerBackendFault("docker_target_mismatch")

    def verify(self, action: ServiceBuild, *, deadline: float) -> str:
        if action != self.manifest(no_cache=action.no_cache):
            raise _refused()
        try:
            _safe_ancestors(self._artifacts, deadline=deadline)
            for name in _PINS:
                _artifact(self._artifacts, name, deadline)
            endpoint = action.target.endpoint
            anchor = self._cli._socket(endpoint)
            self._engine(action, anchor, deadline)
            cached = _Image.model_validate(
                _json(
                    self._cli.read(
                        "image.inspect",
                        endpoint=endpoint,
                        image_id=action.base_image_id,
                        deadline=deadline,
                    )
                )
            )
            if (cached.ID, cached.OS, cached.Architecture) != (
                action.base_image_id,
                "linux",
                "arm64",
            ):
                raise DockerBackendFault("docker_target_mismatch")
            if self._cli._socket(endpoint) != anchor:
                raise DockerBackendFault("docker_target_mismatch")
        except (OSError, ValueError):
            raise _refused() from None
        return action.digest

    def build(
        self,
        approved: ServiceBuild,
        *,
        reviewed_digest: str,
        deadline: float,
    ) -> BuiltServiceImage | Literal["unknown"]:
        return self._adapter.build(approved, reviewed_digest=reviewed_digest, deadline=deadline)

    def build_local(
        self, action: ServiceBuild, context: bytes, *, deadline: float
    ) -> BuiltServiceImage:
        if action != self.manifest(no_cache=action.no_cache):
            raise _refused()
        if hashlib.sha256(context).hexdigest() != action.context_digest:
            raise _refused()
        with _failure_at("base_export"):
            archive = self._export_base(action, deadline)
        with _failure_at("base_verify"):
            base, _ = verify_image_layout(
                _layout(archive, docker_save=True, deadline=deadline),
                platform=action.platform,
                expected_image_id=action.base_image_id,
                prune_docker_save_blobs=True,
                deadline=deadline,
            )
        return self._build_vm(action, context, base, deadline)

    def _export_base(self, action: ServiceBuild, deadline: float) -> bytes:
        """Export the exact cached OCI graph without granting the VM Docker access."""
        endpoint = action.target.endpoint
        self._cli.check()
        anchor = self._cli._socket(endpoint)
        self._engine(action, anchor, deadline)
        archive = exchange_archive(
            (
                str(self._cli.binary),
                "--config",
                str(self._cli.config),
                "--host",
                endpoint,
                "image",
                "save",
                "--platform",
                action.platform,
                "--",
                action.base_image_id,
            ),
            cwd=self._cli.config,
            environment=self._cli._environment(),
            deadline=deadline,
        )
        self._engine(action, anchor, deadline)
        return archive

    def _build_vm(
        self,
        action: ServiceBuild,
        context: bytes,
        base: VerifiedLocalBase,
        deadline: float,
    ) -> BuiltServiceImage:
        stage: BuildFailureStage = "vm_stage"
        try:
            _safe_ancestors(self._artifacts, deadline=deadline)
            with os.scandir(self._cli.home) as entries:
                if sum(1 for _, _entry in zip(range(16), entries, strict=False)) >= 16:
                    raise DockerBackendFault("docker_home_capacity")
            with tempfile.TemporaryDirectory(prefix="build-", dir=self._cli.home) as name:
                directory = Path(name)
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    os.fchmod(fd, 0o700)
                finally:
                    os.close(fd)
                _stage(directory, self._artifacts, base, action, context, deadline)
                stage = "vm_boot"
                _boot(directory, deadline)
                stage = "output_verify"
                image, result = _verified_result(directory, self._source, action, deadline)
                stage = "archive_retain"
                _budget(deadline)
                with (self._cli.home / (image.image_id.removeprefix("sha256:") + ".oci.tar")).open(
                    "xb"
                ) as file:
                    os.fchmod(file.fileno(), 0o600)
                    file.write(result)
                    file.flush()
                    os.fsync(file.fileno())
                fd = os.open(
                    self._cli.home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
                )
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
                _budget(deadline)
                return image
        except BuildStageFault:
            raise
        except (
            DockerBackendFault,
            OSError,
            ValueError,
            KeyError,
            TypeError,
            tarfile.TarError,
            subprocess.SubprocessError,
        ):
            raise BuildStageFault(stage) from None
