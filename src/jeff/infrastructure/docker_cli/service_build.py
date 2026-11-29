"""Verify a local OCI base before handing it to a local-context-only build driver."""

import gzip
import hashlib
import io
import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Protocol
from zlib import error as ZlibError

from jeff.application.compose_service_build import BASE_CONTEXT, BuiltServiceImage, ServiceBuild
from jeff.application.execution import DockerBackendFault

_MAX_BYTES = 256 * 1024 * 1024
_MAX_DOCUMENT = 128 * 1024
_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
_CONFIG = "application/vnd.oci.image.config.v1+json"
_LAYERS = {"application/vnd.oci.image.layer.v1.tar", "application/vnd.oci.image.layer.v1.tar+gzip"}


@dataclass(frozen=True)
class VerifiedLocalBase:
    files: Mapping[str, bytes]
    manifest_digest: str


class LocalOCIBuildDriver(Protocol):
    """Trusted driver seam; never fall back to resolution by image name.

    Export only from the selected local daemon. Import the supplied layout as an
    explicit OCI context or refuse before dispatch; never use a registry resolver
    for it. Disable build-step networking and do not tag or promote the result.
    """

    def export_base(self, action: ServiceBuild, *, deadline: float) -> Mapping[str, bytes]: ...

    def build_with_oci_context(
        self,
        action: ServiceBuild,
        context: bytes,
        *,
        name: str,
        base: VerifiedLocalBase,
        deadline: float,
    ) -> BuiltServiceImage: ...


def _invalid() -> DockerBackendFault:
    return DockerBackendFault("docker_target_mismatch")


def _document(data: bytes) -> dict[str, object]:
    if not 0 < len(data) <= _MAX_DOCUMENT:
        raise _invalid()

    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise _invalid()
            result[key] = value
        return result

    try:
        document = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise _invalid() from None
    if not isinstance(document, dict):
        raise _invalid()
    return document


def _verify_layout(
    action: ServiceBuild, exported: Mapping[str, bytes], *, deadline: float
) -> VerifiedLocalBase:
    base, _ = verify_image_layout(
        exported,
        platform=action.platform,
        expected_image_id=action.base_image_id,
        deadline=deadline,
    )
    return base


def verify_image_layout(
    exported: Mapping[str, bytes],
    *,
    platform: str,
    deadline: float,
    expected_image_id: str | None = None,
    prune_docker_save_blobs: bool = False,
) -> tuple[VerifiedLocalBase, str]:
    if len(exported) > 72 or (prune_docker_save_blobs and expected_image_id is None):
        raise _invalid()
    files = dict(exported)
    if (
        any(not isinstance(data, bytes) for data in files.values())
        or sum(map(len, files.values())) > _MAX_BYTES
        or "index.json" not in files
        or "oci-layout" not in files
        or _document(files["oci-layout"]) != {"imageLayoutVersion": "1.0.0"}
    ):
        raise _invalid()
    used = {"index.json", "oci-layout"}

    def blob(descriptor: object, media: set[str]) -> tuple[str, bytes]:
        if time.monotonic() >= deadline:
            raise DockerBackendFault("docker_timeout")
        if not isinstance(descriptor, dict) or "urls" in descriptor or "data" in descriptor:
            raise _invalid()
        digest, size = descriptor.get("digest"), descriptor.get("size")
        kind = descriptor.get("mediaType")
        if (
            not isinstance(digest, str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None
            or type(size) is not int
            or not isinstance(kind, str)
            or kind not in media
        ):
            raise _invalid()
        path = f"blobs/sha256/{digest[7:]}"
        data = files.get(path)
        if data is None or len(data) != size or hashlib.sha256(data).hexdigest() != digest[7:]:
            raise _invalid()
        used.add(path)
        return digest, data

    index = _document(files["index.json"])
    manifests = index.get("manifests")
    if index.get("schemaVersion") != 2 or not isinstance(manifests, list) or len(manifests) != 1:
        raise _invalid()
    if expected_image_id is None:
        descriptor = manifests[0]
        if not isinstance(descriptor, dict):
            raise _invalid()
        for annotations in (index.get("annotations", {}), descriptor.get("annotations", {})):
            if (
                not isinstance(annotations, dict)
                or {"org.opencontainers.image.ref.name", "io.containerd.image.name"}
                & annotations.keys()
            ):
                raise _invalid()
    manifest_digest, manifest_bytes = blob(manifests[0], {_MANIFEST})
    manifest = _document(manifest_bytes)
    config_digest, config_bytes = blob(manifest.get("config"), {_CONFIG})
    config = _document(config_bytes)
    layers = manifest.get("layers")
    if (
        manifest.get("schemaVersion") != 2
        or (expected_image_id is not None and config_digest != expected_image_id)
        or [config.get("os"), config.get("architecture")] != platform.split("/")
        or not isinstance(layers, list)
        or not 1 <= len(layers) <= 64
    ):
        raise _invalid()
    image_config = config.get("config")
    rootfs = config.get("rootfs")
    if (
        not isinstance(image_config, dict)
        or image_config.get("OnBuild") not in (None, [])
        or image_config.get("Volumes") not in (None, {})
        or not isinstance(rootfs, dict)
        or rootfs.get("type") != "layers"
        or not isinstance(diff_ids := rootfs.get("diff_ids"), list)
        or len(diff_ids) != len(layers)
    ):
        raise _invalid()
    remaining = _MAX_BYTES
    for layer, diff_id in zip(layers, diff_ids, strict=True):
        _, data = blob(layer, _LAYERS)
        assert isinstance(layer, dict)
        if layer["mediaType"].endswith("+gzip"):
            digest = hashlib.sha256()
            try:
                with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
                    while chunk := stream.read(64 * 1024):
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise _invalid()
                        if time.monotonic() >= deadline:
                            raise DockerBackendFault("docker_timeout")
                        digest.update(chunk)
            except (OSError, EOFError, ZlibError):
                raise _invalid() from None
            observed = digest.hexdigest()
        else:
            remaining -= len(data)
            observed = hashlib.sha256(data).hexdigest()
        if remaining < 0 or diff_id != f"sha256:{observed}":
            raise _invalid()
    extras = files.keys() - used
    if extras:
        if not prune_docker_save_blobs:
            raise _invalid()
        for path in extras:
            if time.monotonic() >= deadline:
                raise DockerBackendFault("docker_timeout")
            if re.fullmatch(r"blobs/sha256/[0-9a-f]{64}", path) is None or hashlib.sha256(
                files[path]
            ).hexdigest() != path.removeprefix("blobs/sha256/"):
                raise _invalid()
        # Stage only the graph of the verified, selected image. Never forward extras.
        files = {path: files[path] for path in sorted(used)}
    return VerifiedLocalBase(MappingProxyType(files), manifest_digest), config_digest


class LocalOCIFixtureBuilder:
    """Fail closed unless a trusted local OCI driver is explicitly supplied."""

    def __init__(self, driver: LocalOCIBuildDriver | None = None) -> None:
        self._driver = driver

    def build_local(
        self, action: ServiceBuild, context: bytes, *, deadline: float
    ) -> BuiltServiceImage:
        if self._driver is None:
            raise DockerBackendFault("docker_unsupported")
        if time.monotonic() >= deadline:
            raise DockerBackendFault("docker_timeout")
        if hashlib.sha256(context).hexdigest() != action.context_digest:
            raise _invalid()
        exported = self._driver.export_base(action, deadline=deadline)
        base = _verify_layout(action, exported, deadline=deadline)
        if time.monotonic() >= deadline:
            raise DockerBackendFault("docker_timeout")
        return self._driver.build_with_oci_context(
            action, context, name=BASE_CONTEXT, base=base, deadline=deadline
        )
