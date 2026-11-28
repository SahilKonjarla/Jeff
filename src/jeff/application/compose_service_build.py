"""Reviewed, single-fixture image build; no Docker CLI or filesystem access."""

import hashlib
import io
import tarfile
import time
from typing import Literal, Protocol

from pydantic import StrictBool, ValidationError

from jeff.application.compose_lifecycle import Digest, ImageID, ServiceStart, ServiceTarget, _Fact
from jeff.application.execution import DockerBackendFault
from jeff.domain.execution import fingerprint


class ServiceBuild(_Fact):
    """The context digest binds the generated recipe and the only copied file."""

    action: Literal["build"] = "build"
    target: ServiceTarget
    configuration_digest: Digest
    base_image_id: ImageID
    platform: Literal["linux/arm64", "linux/amd64"]
    context_digest: Digest
    no_cache: StrictBool = False

    @property
    def digest(self) -> str:
        return fingerprint(self.model_dump(mode="json"))


class BuiltServiceImage(_Fact):
    image_id: ImageID
    platform: Literal["linux/arm64", "linux/amd64"]


class LocalFixtureBuilder(Protocol):
    """No generic Docker build fallback. Base resolution must be local-only.

    The implementation must bind the engine, refuse before dispatch if its local
    resolver or exact base is unavailable, and export only an untagged image.
    A generic network-disabled build step alone does not meet this contract.
    """

    def build_local(
        self, action: ServiceBuild, context: bytes, *, deadline: float
    ) -> BuiltServiceImage: ...


BASE_CONTEXT = "jeff-local-base"


def _context(source: bytes) -> bytes:
    recipe = (
        f"FROM {BASE_CONTEXT}\n"
        "COPY service.py /app/service.py\n"
        'ENTRYPOINT ["/usr/local/bin/python", "-I", "-B", "/app/service.py"]\n'
        'CMD ["--host", "0.0.0.0", "--port", "8000"]\n'
    ).encode("ascii")
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name, content in (("Dockerfile", recipe), ("service.py", source)):
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            entry.mode = 0o444
            archive.addfile(entry, io.BytesIO(content))
    return out.getvalue()


class FixtureBuildAdapter:
    """Prepare a bounded review and dispatch only the exact approved context."""

    def __init__(
        self, start: ServiceStart, source: bytes, *, local_builder: LocalFixtureBuilder | None = None
    ) -> None:
        start = ServiceStart.model_validate(start.model_dump())
        if (start.target.project, start.target.service) != ("sandbox-project", "api"):
            raise DockerBackendFault("docker_unsafe_configuration")
        try:
            if not isinstance(source, bytes) or not 0 < len(source) <= 8192 or b"\0" in source:
                raise ValueError
            source.decode("utf-8", "strict")
        except ValueError:
            raise DockerBackendFault("docker_unsafe_configuration") from None
        self._start = start
        self._context = _context(source)
        self._context_digest = hashlib.sha256(self._context).hexdigest()
        self._builder = local_builder

    def manifest(self, *, no_cache: bool = False) -> ServiceBuild:
        return ServiceBuild(
            target=self._start.target,
            configuration_digest=self._start.configuration_digest,
            base_image_id=self._start.image_id,
            platform=self._start.platform,
            context_digest=self._context_digest,
            no_cache=no_cache,
        )

    def build(
        self, approved: ServiceBuild, *, reviewed_digest: str, deadline: float
    ) -> BuiltServiceImage | Literal["unknown"]:
        """Caller must consume a fresh claim and journal intent before calling."""
        try:
            approved = ServiceBuild.model_validate(approved.model_dump())
        except ValidationError:
            raise DockerBackendFault("docker_target_mismatch") from None
        if approved != self.manifest(no_cache=approved.no_cache) or approved.digest != reviewed_digest:
            raise DockerBackendFault("docker_target_mismatch")
        if self._builder is None:
            raise DockerBackendFault("docker_unsupported")
        if time.monotonic() >= deadline:
            raise DockerBackendFault("docker_timeout")
        try:
            observed = self._builder.build_local(approved, self._context, deadline=deadline)
            result = BuiltServiceImage.model_validate(observed.model_dump())
        except (DockerBackendFault, ValidationError):
            return "unknown"
        if result.platform != approved.platform or time.monotonic() >= deadline:
            return "unknown"
        return result
