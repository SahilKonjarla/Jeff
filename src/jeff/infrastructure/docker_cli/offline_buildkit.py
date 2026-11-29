"""Build argument helpers and an unwired same-engine worker prototype.

Production reuses the fixed build arguments in vm_buildkit.py, not this
module's worker. The qualified isolation boundary is the dedicated VM.
"""

import hashlib
import re
import time
from collections.abc import Mapping
from typing import Literal, Protocol

from pydantic import Field, StrictBool

from jeff.application.compose_lifecycle import Digest, ImageID, ResourceIdentity, _Fact
from jeff.application.compose_service_build import BASE_CONTEXT, BuiltServiceImage, ServiceBuild
from jeff.application.execution import DockerBackendFault

from .service_build import VerifiedLocalBase


class OfflineBuildKitSettings(_Fact):
    """Pin an existing worker; this contract never provisions a builder."""

    endpoint: str = Field(pattern=r"^unix:///[^\r\n\x00]+$", max_length=1023)
    engine_id: str = Field(min_length=1, max_length=128)
    worker: ResourceIdentity
    worker_image: ImageID


class BuildKitObservation(_Fact):
    engine_id: str
    worker: ResourceIdentity
    image_id: ImageID
    running: StrictBool
    network_mode: Literal["none"]
    privileged: Literal[False]
    host_mounts: Literal[False]
    published_ports: Literal[False]


class OfflineBuildKitTransport(Protocol):
    """Capture the exact worker and daemon; never discover or provision a worker.

    The transport must revalidate the same engine/worker and isolation at dispatch,
    stage only the supplied bytes in fresh worker-private paths, and export only a
    verified untagged image. No networked resolver, alternate driver or retry.
    """

    def observe(
        self, settings: OfflineBuildKitSettings, *, deadline: float
    ) -> BuildKitObservation: ...

    def export_local_image(
        self,
        settings: OfflineBuildKitSettings,
        image_id: ImageID,
        platform: str,
        *,
        deadline: float,
    ) -> Mapping[str, bytes]: ...

    def run_local_build(
        self,
        settings: OfflineBuildKitSettings,
        expected: BuildKitObservation,
        argv: tuple[str, ...],
        context: bytes,
        base: VerifiedLocalBase,
        *,
        deadline: float,
    ) -> BuiltServiceImage: ...


class OfflineBuildKitDriver:
    """Select only the configured engine and existing network-disabled BuildKit worker."""

    def __init__(
        self, settings: OfflineBuildKitSettings, transport: OfflineBuildKitTransport
    ) -> None:
        self._settings = OfflineBuildKitSettings.model_validate(settings.model_dump())
        self._transport = transport

    def _observe(self, action: ServiceBuild, deadline: float) -> BuildKitObservation:
        settings = self._settings
        if time.monotonic() >= deadline:
            raise DockerBackendFault("docker_timeout")
        if (action.target.endpoint, action.target.engine_id) != (
            settings.endpoint,
            settings.engine_id,
        ):
            raise DockerBackendFault("docker_target_mismatch")
        try:
            observed = BuildKitObservation.model_validate(
                self._transport.observe(settings, deadline=deadline).model_dump()
            )
        except ValueError:
            raise DockerBackendFault("docker_unsafe_configuration") from None
        if not observed.running or (observed.engine_id, observed.worker, observed.image_id) != (
            settings.engine_id,
            settings.worker,
            settings.worker_image,
        ):
            raise DockerBackendFault("docker_target_mismatch")
        if time.monotonic() >= deadline:
            raise DockerBackendFault("docker_timeout")
        return observed

    def export_base(self, action: ServiceBuild, *, deadline: float) -> Mapping[str, bytes]:
        self._observe(action, deadline)
        return self._transport.export_local_image(
            self._settings, action.base_image_id, action.platform, deadline=deadline
        )

    def build_with_oci_context(
        self,
        action: ServiceBuild,
        context: bytes,
        *,
        name: str,
        base: VerifiedLocalBase,
        deadline: float,
    ) -> BuiltServiceImage:
        if (
            name != BASE_CONTEXT
            or re.fullmatch(r"sha256:[0-9a-f]{64}", base.manifest_digest) is None
            or hashlib.sha256(context).hexdigest() != action.context_digest
        ):
            raise DockerBackendFault("docker_unsafe_configuration")
        observed = self._observe(action, deadline)
        argv = _build_argv(action.platform, base.manifest_digest, no_cache=action.no_cache)
        result = self._transport.run_local_build(
            self._settings, observed, argv, context, base, deadline=deadline
        )
        self._observe(action, deadline)
        return result


def _build_argv(platform: str, manifest: str, *, no_cache: bool) -> tuple[str, ...]:
    # Paths are fixed inside the driver-owned, disposable worker staging area.
    return (
        "/usr/bin/buildctl",
        "--addr",
        "unix:///run/buildkit/buildkitd.sock",
        "build",
        "--frontend",
        "dockerfile.v0",
        "--local",
        "context=/jeff-build/context",
        "--local",
        "dockerfile=/jeff-build/context",
        "--oci-layout",
        f"{BASE_CONTEXT}=/jeff-build/base",
        "--opt",
        f"context:{BASE_CONTEXT}=oci-layout://{BASE_CONTEXT}@{manifest}",
        "--opt",
        f"platform={platform}",
        "--opt",
        "force-network-mode=none",
        "--output",
        "type=oci,dest=/jeff-build/result.tar",
        *(("--no-cache",) if no_cache else ()),
    )
