"""Review facts for the packaged native terminal fixture, never a launch capability."""

from pathlib import Path
from typing import Literal, Self
from uuid import UUID

from pydantic import Field, StrictInt, field_validator, model_validator

from jeff.domain.execution import fingerprint

from ._model import _Model, absolute_path
from .pty_session import Columns, Digest, Rows


class NativePtyArtifact(_Model):
    """Signature and hash pins must still be verified against the installed bundle."""

    platform: Literal["darwin/arm64"] = "darwin/arm64"
    bundle_id: Literal["dev.jeff.native-pty-fixture"] = "dev.jeff.native-pty-fixture"
    executable: Literal["jeff-pty"] = "jeff-pty"
    sandbox_policy: Literal["app_sandbox_only_v1"] = "app_sandbox_only_v1"
    executable_sha256: Digest
    info_sha256: Digest
    code_directory_hash: str = Field(pattern=r"^[0-9a-f]{40}$")


class NativePtyLaunchContext(_Model):
    """The entire native spawn environment and working directory shown for review."""

    working_directory: Path
    environment: tuple[tuple[str, str], ...]
    classification: Literal["development"] = "development"

    @field_validator("working_directory")
    @classmethod
    def canonical_directory(cls, value: Path) -> Path:
        return absolute_path(value)

    @model_validator(mode="after")
    def fixed_environment(self) -> Self:
        if self.environment != self._environment(self.working_directory):
            raise ValueError("Only the fixed native terminal environment is allowed.")
        return self

    @staticmethod
    def _environment(workspace: Path) -> tuple[tuple[str, str], ...]:
        return (("HOME", str(workspace)), ("PATH", "/usr/bin:/bin"), ("LC_ALL", "C"))

    @classmethod
    def for_workspace(cls, workspace: Path) -> Self:
        return cls(working_directory=workspace, environment=cls._environment(workspace))


class NativePtySettings(_Model):
    """Installation-owned paths only; no caller may select a binary or working directory."""

    bundle: Path
    workspace: Path
    artifact: NativePtyArtifact

    @field_validator("bundle", "workspace")
    @classmethod
    def canonical(cls, value: Path) -> Path:
        return absolute_path(value)

    @model_validator(mode="after")
    def disjoint(self) -> Self:
        if self.bundle.is_relative_to(self.workspace) or self.workspace.is_relative_to(self.bundle):
            raise ValueError("The native helper and workspace must be disjoint.")
        return self

    @property
    def launch_context(self) -> NativePtyLaunchContext:
        return NativePtyLaunchContext.for_workspace(self.workspace)


class NativePtyLaunchCall(_Model):
    kind: Literal["native_pty_fixture_v1"]
    request_id: UUID
    project_id: UUID
    canonical_root: Path
    approval_id: UUID
    reviewed_digest: Digest

    @field_validator("canonical_root")
    @classmethod
    def root(cls, value: Path) -> Path:
        return absolute_path(value)


class NativePtyManifest(_Model):
    """Declares a native job without extending the Docker PTY grant or argv surface."""

    kind: Literal["native_pty_fixture_v1"] = "native_pty_fixture_v1"
    project_id: UUID
    canonical_root: Path
    session_id: UUID
    artifact: NativePtyArtifact
    # Preserve the digest of completed pre-binding proof records, not launch authority.
    launch_context: NativePtyLaunchContext | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    filesystem: Literal["no_project_view"] = "no_project_view"
    network: Literal["denied"] = "denied"
    input_budget: StrictInt = Field(default=256, ge=256, le=256)
    resize_budget: StrictInt = Field(default=8, ge=8, le=8)
    lifetime_ms: StrictInt = Field(default=15000, ge=15000, le=15000)
    rows: Rows = 24
    columns: Columns = 80

    @field_validator("canonical_root")
    @classmethod
    def root(cls, value: Path) -> Path:
        return absolute_path(value)

    @property
    def digest(self) -> str:
        return fingerprint(self.model_dump(mode="json"))
