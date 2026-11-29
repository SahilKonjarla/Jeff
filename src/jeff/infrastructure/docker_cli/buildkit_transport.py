"""OCI layout parsing and transport for the unwired same-engine build prototype.

The qualified VM path reuses the layout parser, not the Docker worker.
"""

import hashlib
import io
import re
import tarfile
import time
from collections.abc import Callable, Mapping
from typing import Literal

from jeff.application.compose_service_build import BuiltServiceImage
from jeff.application.execution import DockerBackendFault, DockerCLIIdentity

from .build_archive import ARCHIVE_LIMIT, exchange_archive
from .metadata import _json
from .offline_buildkit import BuildKitObservation, OfflineBuildKitSettings, _build_argv
from .service_build import VerifiedLocalBase, verify_image_layout
from .transport import _DockerCLI

_WORKER = (
    "[{{json .Id}},{{json .Created}},{{json .Image}},{{json .State.Running}},"
    "{{json .HostConfig.NetworkMode}},{{json .HostConfig.Privileged}},"
    "{{json .Mounts}},{{json .HostConfig.Binds}},{{json .HostConfig.VolumesFrom}},"
    "{{json .HostConfig.PublishAllPorts}},{{json .HostConfig.PortBindings}},"
    "{{json .HostConfig.PidMode}},{{json .HostConfig.IpcMode}},{{json .HostConfig.UTSMode}},"
    "{{json .HostConfig.Devices}},{{json .HostConfig.DeviceRequests}},"
    "{{json .HostConfig.CapAdd}},{{json .NetworkSettings.Ports}},"
    "{{json .NetworkSettings.Networks}}]"
)
OCI_NAME = re.compile(r"blobs/sha256/[0-9a-f]{64}")
ArchiveIO = Callable[..., bytes]


def _unconfirmed() -> DockerBackendFault:
    return DockerBackendFault("docker_target_mismatch")


def _layout(archive: bytes, *, docker_save: bool, deadline: float) -> dict[str, bytes]:
    if not 0 < len(archive) <= ARCHIVE_LIMIT:
        raise DockerBackendFault("docker_output_limit")
    files: dict[str, bytes] = {}
    seen: set[str] = set()
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as source:
            for member in source:
                if time.monotonic() >= deadline:
                    raise DockerBackendFault("docker_timeout")
                name = member.name
                if name in seen or len(seen) >= 80 or member.pax_headers:
                    raise _unconfirmed()
                seen.add(name)
                if member.isdir() and name in ("blobs", "blobs/sha256"):
                    continue
                if (
                    member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE)
                    or not 0 <= member.size <= ARCHIVE_LIMIT
                ):
                    raise _unconfirmed()
                if docker_save and name in ("manifest.json", "repositories"):
                    continue  # Legacy Docker archive metadata; never staged or trusted.
                if name not in ("index.json", "oci-layout") and OCI_NAME.fullmatch(name) is None:
                    raise _unconfirmed()
                data = source.extractfile(member)
                if data is None:
                    raise _unconfirmed()
                with data:
                    files[name] = data.read()
    except (tarfile.TarError, OSError, ValueError) as error:
        raise _unconfirmed() from error
    if "index.json" not in files or "oci-layout" not in files:
        raise _unconfirmed()
    return files


def _stage(context: bytes, base: VerifiedLocalBase) -> bytes:
    if len(context) > 16384:
        raise _unconfirmed()
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name in ("context", "base", "base/blobs", "base/blobs/sha256"):
            directory = tarfile.TarInfo(name)
            directory.type = tarfile.DIRTYPE
            directory.mode = 0o700
            archive.addfile(directory)

        def add(name: str, data: bytes) -> None:
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode = len(data), 0o400
            archive.addfile(entry, io.BytesIO(data))

        try:
            with tarfile.open(fileobj=io.BytesIO(context), mode="r:") as payload:
                for name in ("Dockerfile", "service.py"):
                    member = payload.next()
                    if (
                        member is None
                        or member.name != name
                        or not member.isfile()
                        or member.size > 8192
                    ):
                        raise _unconfirmed()
                    source = payload.extractfile(member)
                    if source is None:
                        raise _unconfirmed()
                    with source:
                        add(f"context/{name}", source.read())
                if payload.next() is not None:
                    raise _unconfirmed()
        except (tarfile.TarError, OSError, ValueError) as error:
            raise _unconfirmed() from error
        for name, data in sorted(base.files.items()):
            if name not in ("index.json", "oci-layout") and OCI_NAME.fullmatch(name) is None:
                raise _unconfirmed()
            add(f"base/{name}", data)
    return out.getvalue()


class DockerOfflineBuildKitTransport:
    """No worker creation, registry fallback, engine import, or cleanup retry."""

    def __init__(
        self,
        cli: _DockerCLI,
        identity: DockerCLIIdentity,
        *,
        exchange: ArchiveIO = exchange_archive,
    ) -> None:
        if cli.identity != identity:
            raise _unconfirmed()
        self._cli = cli
        self._exchange = exchange

    def observe(self, settings: OfflineBuildKitSettings, *, deadline: float) -> BuildKitObservation:
        endpoint = settings.endpoint
        anchor = self._cli._socket(endpoint)
        if re.fullmatch(r"[0-9a-f]{64}", settings.worker.id) is None:
            raise _unconfirmed()
        engine = _json(
            self._cli._control(
                ("info", "--format", "{{json .ID}}"), endpoint=endpoint, deadline=deadline
            )
        )
        if engine != settings.engine_id or self._cli._socket(endpoint) != anchor:
            raise _unconfirmed()
        row = _json(
            self._cli._control(
                ("container", "inspect", "--format", _WORKER, "--", settings.worker.id),
                endpoint=endpoint,
                deadline=deadline,
            )
        )
        if (
            self._cli._socket(endpoint) != anchor
            or not isinstance(row, list)
            or len(row) != 19
            or row[:3] != [settings.worker.id, settings.worker.created_at, settings.worker_image]
            or row[3] is not True
            or row[4] != "none"
            or row[5] is not False
            or any(value not in (None, []) for value in (*row[6:9], *row[14:17]))
            or row[9] is not False
            or row[10] not in (None, {})
            or row[11] != ""
            or row[12] not in ("", "private", "none")
            or row[13] != ""
            or row[17] not in (None, {})
            or not isinstance(row[18], dict)
            or set(row[18]) != {"none"}
        ):
            raise _unconfirmed()
        return BuildKitObservation(
            engine_id=settings.engine_id,
            worker=settings.worker,
            image_id=settings.worker_image,
            running=True,
            network_mode="none",
            privileged=False,
            host_mounts=False,
            published_ports=False,
        )

    def _archive(
        self,
        settings: OfflineBuildKitSettings,
        args: tuple[str, ...],
        *,
        deadline: float,
        payload: bytes = b"",
        limit: int = ARCHIVE_LIMIT,
    ) -> bytes:
        cli = self._cli
        cli.check()
        anchor = cli._socket(settings.endpoint)
        self.observe(settings, deadline=deadline)
        if cli._socket(settings.endpoint) != anchor:
            raise _unconfirmed()
        data = self._exchange(
            (str(cli.binary), "--config", str(cli.config), "--host", settings.endpoint, *args),
            cwd=cli.config,
            environment=cli._environment(),
            deadline=deadline,
            payload=payload,
            limit=limit,
        )
        self.observe(settings, deadline=deadline)
        if cli._socket(settings.endpoint) != anchor or time.monotonic() >= deadline:
            raise _unconfirmed()
        return data

    def export_local_image(
        self, settings: OfflineBuildKitSettings, image_id: str, platform: str, *, deadline: float
    ) -> Mapping[str, bytes]:
        if re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) is None or platform not in (
            "linux/arm64",
            "linux/amd64",
        ):
            raise _unconfirmed()
        tar = self._archive(
            settings, ("image", "save", "--platform", platform, "--", image_id), deadline=deadline
        )
        verified, _ = verify_image_layout(
            _layout(tar, docker_save=True, deadline=deadline),
            platform=platform,
            expected_image_id=image_id,
            prune_docker_save_blobs=True,
            deadline=deadline,
        )
        return verified.files

    def run_local_build(
        self,
        settings: OfflineBuildKitSettings,
        expected: BuildKitObservation,
        argv: tuple[str, ...],
        context: bytes,
        base: VerifiedLocalBase,
        *,
        deadline: float,
    ) -> BuiltServiceImage:
        platform = _platform_option(argv)
        if (
            settings.engine_id != expected.engine_id
            or argv != _build_argv(platform, base.manifest_digest, no_cache="--no-cache" in argv)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", base.manifest_digest) is None
            or self.observe(settings, deadline=deadline) != expected
        ):
            raise _unconfirmed()
        payload = _stage(context, base)
        worker = settings.worker.id
        self._archive(
            settings,
            ("exec", "--", worker, "/bin/mkdir", "-m", "700", "/jeff-build"),
            deadline=deadline,
            limit=4096,
        )
        self._archive(
            settings,
            ("exec", "-i", "--", worker, "/bin/tar", "-xf", "-", "-C", "/jeff-build"),
            deadline=deadline,
            payload=payload,
            limit=4096,
        )
        self._archive(settings, ("exec", "--", worker, *argv), deadline=deadline, limit=65536)
        result = self._archive(
            settings,
            ("exec", "--", worker, "/bin/cat", "/jeff-build/result.tar"),
            deadline=deadline,
        )
        _, image_id = verify_image_layout(
            _layout(result, docker_save=False, deadline=deadline),
            platform=platform,
            deadline=deadline,
        )
        return BuiltServiceImage(image_id=image_id, platform=platform)


def _platform_option(argv: tuple[str, ...]) -> Literal["linux/arm64", "linux/amd64"]:
    choices = [value[9:] for value in argv if value.startswith("platform=")]
    if choices == ["linux/arm64"]:
        return "linux/arm64"
    if choices == ["linux/amd64"]:
        return "linux/amd64"
    raise _unconfirmed()
