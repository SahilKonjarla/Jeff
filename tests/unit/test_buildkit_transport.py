"""Fixed archive transfer and offline worker gates using synthetic Docker replies."""

import hashlib
import io
import json
import tarfile
import time
from pathlib import Path

import pytest
from test_compose_lifecycle import _resources, _start

from jeff.application.compose_service_build import BuiltServiceImage, FixtureBuildAdapter
from jeff.application.execution import DockerBackendFault, DockerCLIIdentity
from jeff.infrastructure.docker_cli.buildkit_transport import DockerOfflineBuildKitTransport
from jeff.infrastructure.docker_cli.offline_buildkit import (
    OfflineBuildKitDriver,
    OfflineBuildKitSettings,
)
from jeff.infrastructure.docker_cli.service_build import LocalOCIFixtureBuilder
from jeff.infrastructure.docker_cli.transport import _DockerCLI


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _image(layer: bytes, *, tagged: bool = False) -> tuple[str, dict[str, bytes]]:
    files = {"oci-layout": b'{"imageLayoutVersion":"1.0.0"}'}

    def add(kind: str, data: bytes) -> dict[str, object]:
        digest = _sha(data)
        files[f"blobs/sha256/{digest[7:]}"] = data
        return {
            "mediaType": f"application/vnd.oci.image.{kind}",
            "digest": digest,
            "size": len(data),
        }

    layer_ref = add("layer.v1.tar", layer)
    config = add(
        "config.v1+json",
        json.dumps(
            {
                "os": "linux",
                "architecture": "arm64",
                "config": {},
                "rootfs": {"type": "layers", "diff_ids": [_sha(layer)]},
            }
        ).encode(),
    )
    manifest = add(
        "manifest.v1+json",
        json.dumps(
            {
                "schemaVersion": 2,
                "config": config,
                "layers": [layer_ref],
            }
        ).encode(),
    )
    if tagged:
        manifest["annotations"] = {"org.opencontainers.image.ref.name": "unexpected:latest"}
    files["index.json"] = json.dumps({"schemaVersion": 2, "manifests": [manifest]}).encode()
    return str(config["digest"]), files


def _tar(files: dict[str, bytes]) -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return output.getvalue()


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "network",
        "collision",
        "unsafe_export",
        "bad_extra_blob",
        "extra_result_blob",
        "tagged_result",
    ],
)
def test_fixed_archive_exchange(fault: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    base_id, base = _image(b"base layer")
    result_id, result = _image(b"result layer", tagged=fault == "tagged_result")
    extra = b"unreferenced docker save blob"
    extra_name = "blobs/sha256/" + _sha(extra).removeprefix("sha256:")
    if fault == "extra_result_blob":
        result[extra_name] = extra
    start = _start().model_copy(update={"image_id": base_id})
    settings = OfflineBuildKitSettings(
        endpoint=start.target.endpoint,
        engine_id=start.target.engine_id,
        worker=_resources().container,
        worker_image="sha256:" + "f" * 64,
    )
    cli = object.__new__(_DockerCLI)
    binary = Path("/fixture/docker")
    cli.binary, cli.config, cli.home = binary, Path("/fixture/config"), Path("/fixture/home")
    cli.identity = DockerCLIIdentity(path=binary, sha256="a" * 64, size=1)
    monkeypatch.setattr(cli, "_socket", lambda endpoint: (1,))
    monkeypatch.setattr(cli, "check", lambda: None)

    def control(args: tuple[str, ...], *, endpoint: str, deadline: float) -> bytes:
        assert endpoint == settings.endpoint and deadline > time.monotonic()
        if args[0] == "info":
            return json.dumps(settings.engine_id).encode()
        assert args[:2] == ("container", "inspect") and args[-1] == settings.worker.id
        return json.dumps(
            [
                settings.worker.id,
                settings.worker.created_at,
                settings.worker_image,
                True,
                "bridge" if fault == "network" else "none",
                False,
                [],
                None,
                None,
                False,
                {},
                "",
                "private",
                "",
                [],
                None,
                None,
                {},
                {"none": {}},
            ]
        ).encode()

    monkeypatch.setattr(cli, "_control", control)
    transfers: list[str] = []

    def exchange(
        argv: tuple[str, ...],
        *,
        cwd: Path,
        environment: dict[str, str],
        deadline: float,
        payload: bytes,
        limit: int,
    ) -> bytes:
        assert argv[:5] == (str(binary), "--config", str(cli.config), "--host", settings.endpoint)
        assert (
            cwd == cli.config and environment == cli._environment() and deadline > time.monotonic()
        )
        args = argv[5:]
        if args[0] == "image":
            transfers.append("save")
            assert args == ("image", "save", "--platform", "linux/arm64", "--", base_id)
            files = base | {
                "manifest.json": b"[]",
                extra_name: extra if fault != "bad_extra_blob" else b"drift",
            }
            if fault == "unsafe_export":
                files["../outside"] = b"not a layout file"
            return _tar(files)
        assert args[0] == "exec" and args[args.index("--") + 1] == settings.worker.id
        command = args[args.index("--") + 2 :]
        match command[0]:
            case "/bin/mkdir":
                transfers.append("mkdir")
                assert command == ("/bin/mkdir", "-m", "700", "/jeff-build")
                if fault == "collision":
                    raise DockerBackendFault("docker_command_failed")
            case "/bin/tar":
                transfers.append("stage")
                assert args[1] == "-i" and command == ("/bin/tar", "-xf", "-", "-C", "/jeff-build")
                with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
                    assert {entry.name for entry in archive if entry.isfile()} == {
                        "context/Dockerfile",
                        "context/service.py",
                        *(f"base/{name}" for name in base),
                    }
            case "/usr/bin/buildctl":
                transfers.append("build")
                assert "force-network-mode=none" in command and "--no-cache" in command
                assert not payload and limit == 65536
            case "/bin/cat":
                transfers.append("result")
                assert command == ("/bin/cat", "/jeff-build/result.tar")
                return _tar(result)
            case _:
                pytest.fail(f"Unexpected Docker operation: {args}")
        return b""

    transport = DockerOfflineBuildKitTransport(cli, cli.identity, exchange=exchange)
    driver = OfflineBuildKitDriver(settings, transport)
    adapter = FixtureBuildAdapter(
        start,
        b"print('fixture')\n",
        worker_digest="c" * 64,
        local_builder=LocalOCIFixtureBuilder(driver),
    )
    reviewed = adapter.manifest(no_cache=True)
    outcome = adapter.build(
        reviewed, reviewed_digest=reviewed.digest, deadline=time.monotonic() + 5
    )
    assert outcome == (
        BuiltServiceImage(image_id=result_id, platform="linux/arm64")
        if fault is None
        else "unknown"
    )
    assert transfers == {
        "network": [],
        "unsafe_export": ["save"],
        "bad_extra_blob": ["save"],
        "collision": ["save", "mkdir"],
    }.get(fault or "", ["save", "mkdir", "stage", "build", "result"])
