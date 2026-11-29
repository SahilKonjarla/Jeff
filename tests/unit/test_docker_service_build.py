"""Local-context verification without Docker, disk staging, or registry access."""

import gzip
import hashlib
import json
import time

import pytest

from jeff.application.compose_service_build import (
    BuiltServiceImage,
    FixtureBuildAdapter,
    ServiceBuild,
)
from jeff.infrastructure.docker_cli.service_build import LocalOCIFixtureBuilder, VerifiedLocalBase

from test_compose_lifecycle import _start


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("fault", [None, "base", "platform", "layer", "url", "extra", "trigger"])
def test_only_verified_oci_context_reaches_driver(fault: str | None) -> None:
    files = {"oci-layout": b'{"imageLayoutVersion":"1.0.0"}'}

    def add(media: str, data: bytes) -> dict[str, object]:
        digest = _digest(data)
        files[f"blobs/sha256/{digest[7:]}"] = data
        return {
            "mediaType": "application/vnd.oci.image." + media,
            "digest": digest,
            "size": len(data),
        }

    diff = b"fixture layer"
    layer = add("layer.v1.tar+gzip", gzip.compress(diff if fault != "layer" else b"substituted"))
    if fault == "url":
        layer["urls"] = ["https://invalid.example/layer"]
    config = add(
        "config.v1+json",
        json.dumps(
            {
                "os": "linux",
                "architecture": "amd64" if fault == "platform" else "arm64",
                "rootfs": {"type": "layers", "diff_ids": [_digest(diff)]},
                "config": {"OnBuild": ["RUN false"]} if fault == "trigger" else {},
            }
        ).encode(),
    )
    manifest = add(
        "manifest.v1+json",
        json.dumps(
            {
                "schemaVersion": 2,
                "config": config,
                "layers": [layer],
            }
        ).encode(),
    )
    files["index.json"] = json.dumps({"schemaVersion": 2, "manifests": [manifest]}).encode()
    if fault == "extra":
        files["unexpected"] = b"unreviewed"
    start = _start()
    if fault != "base":
        start = start.model_copy(update={"image_id": config["digest"]})
    calls: list[str] = []
    image = BuiltServiceImage(image_id="sha256:" + "a" * 64, platform="linux/arm64")

    class Driver:
        def export_base(self, action: ServiceBuild, *, deadline: float) -> dict[str, bytes]:
            assert action.base_image_id == start.image_id and action.target == start.target
            calls.append("export")
            return files

        def build_with_oci_context(
            self,
            action: ServiceBuild,
            context: bytes,
            *,
            name: str,
            base: VerifiedLocalBase,
            deadline: float,
        ) -> BuiltServiceImage:
            calls.append("build")
            assert name == "jeff-local-base" and base.manifest_digest == manifest["digest"]
            assert dict(base.files) == files and _digest(context)[7:] == action.context_digest
            assert action.no_cache and time.monotonic() < deadline
            return image

    adapter = FixtureBuildAdapter(
        start,
        b"print('fixture')\n",
        worker_digest="c" * 64,
        local_builder=LocalOCIFixtureBuilder(Driver()),
    )
    reviewed = adapter.manifest(no_cache=True)
    result = adapter.build(reviewed, reviewed_digest=reviewed.digest, deadline=time.monotonic() + 5)
    assert result == (image if fault is None else "unknown")
    assert calls == (["export", "build"] if fault is None else ["export"])
