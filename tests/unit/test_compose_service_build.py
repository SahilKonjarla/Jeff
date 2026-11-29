"""Review exact fixture build bytes with a fake local-only builder."""

import hashlib
import io
import tarfile
import time

import pytest
from pydantic import ValidationError

from jeff.application.compose_service_build import (
    BuiltServiceImage,
    FixtureBuildAdapter,
    ServiceBuild,
)
from jeff.application.execution import DockerBackendFault

from test_compose_lifecycle import _start

_SOURCE = b"print('public fixture')\n"


@pytest.mark.parametrize("fault", [None, "base_unavailable", "wrong_platform"])
def test_exact_build_context_and_outcome(fault: str | None) -> None:
    start = _start()
    calls: list[bytes] = []

    class Builder:
        def build_local(
            self, action: ServiceBuild, context: bytes, *, deadline: float
        ) -> BuiltServiceImage:
            calls.append(context)
            assert deadline > time.monotonic()
            assert action.target == start.target and action.no_cache is True
            assert hashlib.sha256(context).hexdigest() == action.context_digest
            with tarfile.open(fileobj=io.BytesIO(context)) as archive:
                assert archive.getnames() == ["Dockerfile", "service.py"]
                recipe = archive.extractfile("Dockerfile")
                fixture = archive.extractfile("service.py")
                assert recipe is not None and fixture is not None
                assert recipe.read().splitlines()[:2] == [
                    b"FROM jeff-local-base",
                    b"COPY service.py /app/service.py",
                ]
                assert fixture.read() == _SOURCE
            if fault == "base_unavailable":
                raise DockerBackendFault("docker_unavailable")
            return BuiltServiceImage(
                image_id="sha256:" + "a" * 64,
                platform="linux/amd64" if fault == "wrong_platform" else "linux/arm64",
            )

    adapter = FixtureBuildAdapter(start, _SOURCE, worker_digest="c" * 64, local_builder=Builder())
    proposal = adapter.manifest(no_cache=True)
    equivalent = FixtureBuildAdapter(start, _SOURCE, worker_digest="c" * 64).manifest(no_cache=True)
    assert proposal.digest == equivalent.digest
    assert proposal.digest != adapter.manifest().digest
    assert (
        proposal.digest
        != FixtureBuildAdapter(start, b"different", worker_digest="c" * 64)
        .manifest(no_cache=True)
        .digest
    )
    result = adapter.build(proposal, reviewed_digest=proposal.digest, deadline=time.monotonic() + 5)
    assert len(calls) == 1
    if fault is None:
        assert isinstance(result, BuiltServiceImage) and result.image_id != start.image_id
    else:
        assert result == "unknown"
    assert adapter.manifest(no_cache=True) == proposal  # No promotion to the service start image.


def test_build_refuses_invalid_review_or_missing_local_builder() -> None:
    adapter = FixtureBuildAdapter(_start(), _SOURCE, worker_digest="c" * 64)
    proposal = adapter.manifest()
    deadline = time.monotonic() + 5
    for changed in (
        {"context_digest": "0" * 64},
        {"base_image_id": "sha256:" + "0" * 64},
        {"platform": "linux/amd64"},
        {"no_cache": True},
    ):
        with pytest.raises(DockerBackendFault, match="docker_target_mismatch"):
            adapter.build(
                proposal.model_copy(update=changed),
                reviewed_digest=proposal.digest,
                deadline=deadline,
            )
    with pytest.raises(DockerBackendFault, match="docker_unsupported"):
        adapter.build(proposal, reviewed_digest=proposal.digest, deadline=deadline)
    with pytest.raises(ValidationError):
        ServiceBuild.model_validate(proposal.model_dump() | {"build_args": {"ARG": "value"}})
    with pytest.raises(ValidationError):
        ServiceBuild.model_validate(proposal.model_dump() | {"no_cache": "true"})


@pytest.mark.parametrize("source", [b"", b"\0", b"\xff", b"x" * 8193])
def test_unreviewable_fixture_bytes_are_refused(source: bytes) -> None:
    with pytest.raises(DockerBackendFault, match="docker_unsafe_configuration"):
        FixtureBuildAdapter(_start(), source, worker_digest="c" * 64)
