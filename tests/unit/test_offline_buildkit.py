"""Exact offline builder selection and fixed command planning with synthetic transport."""

import hashlib
import time
from collections.abc import Mapping

import pytest

from jeff.application.compose_service_build import BuiltServiceImage, FixtureBuildAdapter, ServiceBuild
from jeff.application.execution import DockerBackendFault
from jeff.infrastructure.docker_cli.offline_buildkit import (
    BuildKitObservation,
    OfflineBuildKitDriver,
    OfflineBuildKitSettings,
)
from jeff.infrastructure.docker_cli.service_build import VerifiedLocalBase

from test_compose_lifecycle import _resources, _start


@pytest.mark.parametrize(
    "fault", [None, "engine", "worker", "image", "stopped", "network", "mounts", "changed_after"]
)
def test_offline_driver_never_falls_back(fault: str | None) -> None:
    start = _start()
    context = b"reviewed context"
    action = FixtureBuildAdapter(start, b"fixture", worker_digest="c" * 64).manifest(no_cache=True).model_copy(
        update={"context_digest": hashlib.sha256(context).hexdigest()}
    )
    settings = OfflineBuildKitSettings(
        endpoint=start.target.endpoint, engine_id=start.target.engine_id,
        worker=_resources().container, worker_image="sha256:" + "e" * 64,
    )
    layout = VerifiedLocalBase({"index.json": b"verified by upstream adapter"}, "sha256:" + "a" * 64)
    image = BuiltServiceImage(image_id="sha256:" + "f" * 64, platform=start.platform)
    calls: list[str] = []

    class Transport:
        def observe(self, selected: OfflineBuildKitSettings, *, deadline: float) -> BuildKitObservation:
            assert selected == settings and deadline > time.monotonic()
            calls.append("observe")
            return BuildKitObservation(
                engine_id=settings.engine_id, worker=settings.worker, image_id=settings.worker_image,
                running=True, network_mode="none", privileged=False, host_mounts=False,
                published_ports=False,
            ).model_copy(update={
                "engine": {"engine_id": "other"}, "worker": {"worker": _resources().network},
                "image": {"image_id": start.image_id}, "stopped": {"running": False},
                "network": {"network_mode": "bridge"}, "mounts": {"host_mounts": True},
                "changed_after": {"running": False} if "build" in calls else {},
            }.get(fault, {}))

        def export_local_image(
            self, selected: OfflineBuildKitSettings, image_id: str, platform: str, *, deadline: float
        ) -> Mapping[str, bytes]:
            assert selected == settings and image_id == start.image_id and platform == start.platform
            calls.append("export")
            return layout.files

        def run_local_build(
            self, selected: OfflineBuildKitSettings, expected: BuildKitObservation,
            argv: tuple[str, ...], payload: bytes, base: VerifiedLocalBase, *, deadline: float,
        ) -> BuiltServiceImage:
            assert selected == settings and expected.worker == settings.worker
            assert payload == context and base is layout
            assert argv[:5] == (
                "/usr/bin/buildctl", "--addr", "unix:///run/buildkit/buildkitd.sock", "build", "--frontend",
            )
            assert "jeff-local-base=/jeff-build/base" in argv
            assert f"context:jeff-local-base=oci-layout://jeff-local-base@{layout.manifest_digest}" in argv
            assert "force-network-mode=none" in argv and "--no-cache" in argv
            assert "type=oci,dest=/jeff-build/result.tar" in argv
            assert "--allow" not in argv and "--tag" not in argv and "--push" not in argv
            calls.append("build")
            return image

    driver = OfflineBuildKitDriver(settings, Transport())
    deadline = time.monotonic() + 5

    def build(reviewed: ServiceBuild) -> BuiltServiceImage:
        return driver.build_with_oci_context(
            reviewed, context, name="jeff-local-base", base=layout, deadline=deadline
        )

    if fault is None:
        assert driver.export_base(action, deadline=deadline) == layout.files
        with pytest.raises(DockerBackendFault, match="docker_unsafe_configuration"):
            build(action.model_copy(update={"context_digest": "0" * 64}))
        assert build(action) == image
        assert calls == ["observe", "export", "observe", "build", "observe"]
    else:
        with pytest.raises(DockerBackendFault):
            build(action)
        assert calls == (["observe", "build", "observe"] if fault == "changed_after" else ["observe"])
