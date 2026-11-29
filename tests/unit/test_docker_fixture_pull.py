"""Pinned pull contract with no registry or Docker connection."""

import json
import time
from pathlib import Path

import pytest

from jeff.application.compose_lifecycle import ServiceImagePull
from jeff.application.execution import DockerBackendFault, DockerCLIIdentity
from jeff.infrastructure.docker_cli.service_lifecycle import DockerFixtureService
from jeff.infrastructure.docker_cli.transport import _DockerCLI

from test_compose_lifecycle import _start


@pytest.mark.parametrize(
    "fault",
    [None, "digest", "config", "registry", "engine", "pull_lost", "image", "platform", "repo"],
)
def test_pull_is_exact_and_never_retried(
    monkeypatch: pytest.MonkeyPatch, fault: str | None
) -> None:
    cli = object.__new__(_DockerCLI)
    cli.identity = DockerCLIIdentity(path=Path("/fixture/docker"), sha256="a" * 64, size=1)
    start = _start()
    source = b"print('fixture')\n"
    prototype = DockerFixtureService(cli, start.target, source)
    start = start.model_copy(update={"configuration_digest": prototype.configuration_digest})
    adapter = DockerFixtureService(cli, start.target, source, configured_start=start)
    digest = "sha256:" + "c" * 64
    action = ServiceImagePull(
        target=start.target,
        registry_digest=digest,
        image_id=start.image_id,
        platform=start.platform,
        configuration_digest="d" * 64 if fault == "config" else start.configuration_digest,
    )
    pulls: list[tuple[str, ...]] = []

    def control(args: tuple[str, ...], *, endpoint: str, deadline: float) -> bytes:
        assert endpoint == start.target.endpoint and deadline > time.monotonic()
        if args[0] == "info":
            return json.dumps(
                "other-engine" if fault == "engine" else start.target.engine_id
            ).encode()
        if args[:2] == ("image", "pull"):
            assert args == ("image", "pull", "--platform", start.platform, "--", action.reference)
            pulls.append(args)
            if fault == "pull_lost":
                raise DockerBackendFault("docker_mutation_unconfirmed")
            return b""
        assert args[:2] == ("image", "inspect") and args[-1] == action.reference
        assert len(pulls) == 1
        return json.dumps(
            [
                "sha256:" + "f" * 64 if fault == "image" else start.image_id,
                "linux",
                "amd64" if fault == "platform" else "arm64",
                None,
                [f"other@{digest}" if fault == "repo" else f"python@{digest}"],
            ]
        ).encode()

    monkeypatch.setattr(cli, "_socket", lambda _: (1,))
    monkeypatch.setattr(cli, "_control", control)

    def acquire() -> str:
        return adapter.acquire_image(
            action,
            reviewed_digest="0" * 64 if fault == "digest" else action.digest,
            declared_registry_digest="sha256:" + "0" * 64 if fault == "registry" else digest,
            deadline=time.monotonic() + 5,
        )

    if fault in ("digest", "config", "registry", "engine"):
        with pytest.raises(DockerBackendFault, match="docker_target_mismatch"):
            acquire()
        assert not pulls
    else:
        assert acquire() == ("acquired" if fault is None else "unknown")
        assert len(pulls) == 1
