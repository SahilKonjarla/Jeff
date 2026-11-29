"""Verify the fixed VM boundary with fake process or file I/O; no VM boot."""

import gzip
import hashlib
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from test_compose_lifecycle import _start

from jeff.application.compose_service_build import BuildStageFault, _context
from jeff.application.execution import DockerBackendFault
from jeff.infrastructure.docker_cli import vm_buildkit as vm
from jeff.infrastructure.docker_cli.build_archive import ARCHIVE_LIMIT
from jeff.infrastructure.docker_cli.service_build import VerifiedLocalBase
from jeff.infrastructure.docker_cli.transport import _DockerCLI
from jeff.infrastructure.docker_cli.vm_buildkit_boot import _MARKERS, _boot


@pytest.mark.parametrize("fault", [None, "drift", "symlink", "writable"])
def test_verify_only_exact_installation_artifact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str | None,
) -> None:
    raw = b"synthetic runtime file"
    artifact = tmp_path / "Image"
    artifact.write_bytes(raw)
    monkeypatch.setattr(vm, "_PINS", {"Image": (len(raw), hashlib.sha256(raw).hexdigest())})
    if fault == "drift":
        artifact.write_bytes(b"x" * len(raw))
    elif fault == "symlink":
        moved = artifact.rename(tmp_path / "real")
        artifact.symlink_to(moved)
    elif fault == "writable":
        artifact.chmod(0o666)
    if fault is None:
        assert vm._artifact(tmp_path, "Image", time.monotonic() + 1, retain=True) == raw
    else:
        with pytest.raises((DockerBackendFault, OSError)):
            vm._artifact(tmp_path, "Image", time.monotonic() + 1, retain=True)


@pytest.mark.parametrize("stage", [None, "vm_boot", "guest_build", "guest_export"])
def test_vm_device_list_has_no_network_or_host_mounts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str | None,
) -> None:
    calls: list[tuple[str, ...]] = []

    def popen(argv: tuple[str, ...], **options: object) -> SimpleNamespace:
        calls.append(argv)
        assert options["cwd"] == tmp_path
        assert options["env"] == {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "LC_ALL": "C"}
        if stage != "vm_boot":
            markers = (
                _MARKERS
                if stage is None
                else _MARKERS[:2] + (b"JEFF_BK_FAIL:" + stage.removeprefix("guest_").encode(),)
            )
            (tmp_path / "console.log").write_bytes(b"\r\n".join(markers) + b"\r\n")
        return SimpleNamespace(poll=lambda: 0 if stage is None else 1)

    monkeypatch.setattr(subprocess, "Popen", popen)
    if stage is None:
        _boot(tmp_path, time.monotonic() + 1)
    else:
        with pytest.raises(BuildStageFault) as error:
            _boot(tmp_path, time.monotonic() + 1)
        assert error.value.stage == stage
    assert len(calls) == 1
    argv = calls[0]
    assert [argv[i + 1] for i, part in enumerate(argv) if part == "--device"] == [
        f"virtio-serial,logFilePath={tmp_path}/console.log",
        f"virtio-blk,path={tmp_path}/result.raw",
        "virtio-rng",
    ]


def test_production_staging_packages_the_exact_base_and_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = cast(_DockerCLI, SimpleNamespace(home=tmp_path))
    worker = vm.VerifiedVMBuildKit(cli, _start(), b"fixture", tmp_path)
    action = worker.manifest(no_cache=True)
    archive = {"oci-layout": b'{"imageLayoutVersion":"1.0.0"}', "index.json": b"base index"}
    base = VerifiedLocalBase(archive, "sha256:" + "e" * 64)
    monkeypatch.setattr(
        vm,
        "_artifact",
        lambda _root, name, _end, *, retain: (
            gzip.compress(b"vendor initrd") if name == "initramfs-virt" else name.encode()
        ),
    )
    vm._stage(tmp_path, tmp_path, base, action, _context(b"fixture"), time.monotonic() + 2)
    assert (tmp_path / "vfkit").stat().st_mode & 0o777 == 0o500
    assert (tmp_path / "result.raw").stat().st_size == vm._OFFSET + ARCHIVE_LIMIT
    packed = gzip.decompress((tmp_path / "initrd").read_bytes())
    assert packed.startswith(b"vendor initrd070701")
    assert b"proof/base.tar\0" in packed and b"base index" in packed
    assert b"proof/context.tar\0" in packed and b"fixture" in packed
    assert b"force-network-mode=none" in packed and b"--no-cache" in packed


def test_review_changes_with_exact_vm_bundle_or_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = cast(_DockerCLI, SimpleNamespace(home=tmp_path))
    worker = vm.VerifiedVMBuildKit(cli, _start(), b"fixture", tmp_path)
    reviewed = worker.manifest()
    assert reviewed.digest != worker.manifest(no_cache=True).digest
    assert (
        reviewed.worker_digest
        == vm.VerifiedVMBuildKit(cli, _start(), b"different", tmp_path).manifest().worker_digest
    )
    assert (
        reviewed.digest
        != vm.VerifiedVMBuildKit(cli, _start(), b"different", tmp_path).manifest().digest
    )
    monkeypatch.setattr(vm, "_PINS", vm._PINS | {"vfkit": (1, "b" * 64)})
    assert (
        reviewed.worker_digest
        != vm.VerifiedVMBuildKit(cli, _start(), b"fixture", tmp_path).manifest().worker_digest
    )
