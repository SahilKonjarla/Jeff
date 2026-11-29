"""Durable review and one-time claim facts for an explicitly interactive job."""

from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, StrictInt, field_validator, model_validator

from jeff.domain.execution import AuthorityState, fingerprint

from ._model import _Model, absolute_path
from .native_pty import NativePtyManifest
from .pty_session import Digest, PtyGrant


class PtyManifest(_Model):
    kind: Literal["interactive_pty_v1"]
    project_id: UUID
    canonical_root: Path
    session_id: UUID
    grant: PtyGrant

    @field_validator("canonical_root")
    @classmethod
    def root(cls, value: Path) -> Path:
        return absolute_path(value)

    @property
    def digest(self) -> str:
        return fingerprint(self.model_dump(mode="json"))


InteractiveManifest = Annotated[PtyManifest | NativePtyManifest, Field(discriminator="kind")]


class PtyAuthorityOperation(_Model):
    kind: Literal["pty_authority_v1"] = "pty_authority_v1"
    operation: Literal["propose", "approve", "deny", "show", "claim"]
    request_id: UUID
    project_id: UUID
    canonical_root: Path
    owner_instance_id: UUID
    approval_id: UUID | None = None
    manifest: InteractiveManifest | None = None
    current_manifest_digest: Digest | None = None

    @field_validator("canonical_root")
    @classmethod
    def root(cls, value: Path) -> Path:
        return absolute_path(value)

    @model_validator(mode="after")
    def coherent(self) -> Self:
        if (
            (self.operation == "propose") != (self.manifest is not None)
            or (self.operation != "propose") != (self.approval_id is not None)
            or (self.operation in ("propose", "approve", "claim"))
            != (self.current_manifest_digest is not None)
        ):
            raise ValueError("Incomplete interactive authority operation.")
        if isinstance(self.manifest, NativePtyManifest) and self.manifest.launch_context is None:
            raise ValueError("New native terminal reviews must bind their launch context.")
        return self


class PtyContainerBirth(_Model):
    """Persisted identity for comparison only; not a live Docker handle."""

    engine_id: str = Field(min_length=1, max_length=128)
    container_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    created_at: str = Field(min_length=20, max_length=64, pattern=r"^[0-9TZ:.+-]+$")


class PtyAuthorityRecord(_Model):
    kind: Literal["interactive_pty_v1"] = "interactive_pty_v1"
    proposal_id: UUID
    approval_id: UUID
    job_id: UUID
    project_id: UUID
    canonical_root: Path
    owner_instance_id: UUID
    manifest: InteractiveManifest
    manifest_digest: Digest
    state: AuthorityState
    created_at_ms: StrictInt = Field(ge=0)
    expires_at_ms: StrictInt = Field(ge=0)
    claim_id: UUID | None = None
    claim_state: Literal["claimed", "unknown", "finished"] | None = None
    claimed_at_ms: StrictInt | None = Field(default=None, ge=0)
    launch_intent_recorded: Literal[True] | None = None
    container_birth: PtyContainerBirth | None = None
    native_pid: StrictInt | None = Field(
        default=None, ge=1, le=2**31 - 1, exclude_if=lambda value: value is None
    )
    stop_phase: Literal["intent", "cancelled"] | None = None
    exit_phase: Literal["remove_intent", "exited"] | None = None
    exit_code: StrictInt | None = Field(default=None, ge=0, le=255)

    @model_validator(mode="after")
    def coherent(self) -> Self:
        consumed = self.state == AuthorityState.CONSUMED
        native = isinstance(self.manifest, NativePtyManifest)
        birth = self.native_pid if native else self.container_birth
        if (
            self.manifest_digest != self.manifest.digest
            or (self.project_id, self.canonical_root)
            != (self.manifest.project_id, self.manifest.canonical_root)
            or self.expires_at_ms <= self.created_at_ms
            or (self.launch_intent_recorded is not None and not consumed)
            or (native and (self.container_birth is not None or self.exit_phase == "remove_intent"))
            or (not native and self.native_pid is not None)
            or (birth is not None and self.launch_intent_recorded is not True)
            or (self.stop_phase is not None and birth is None)
            or ((self.exit_phase is None) != (self.exit_code is None))
            or (self.exit_phase is not None and (birth is None or self.stop_phase is not None))
            or (self.stop_phase == "cancelled" and self.claim_state != "finished")
            or (self.exit_phase == "exited" and self.claim_state != "finished")
            or any(
                (value is not None) != consumed
                for value in (
                    self.claim_id,
                    self.claim_state,
                    self.claimed_at_ms,
                )
            )
            or (
                self.claimed_at_ms is not None
                and not (self.created_at_ms <= self.claimed_at_ms < self.expires_at_ms)
            )
        ):
            raise ValueError("Interactive review or claim facts do not match.")
        return self


class PtyAuthorityResult(_Model):
    record: PtyAuthorityRecord
    # In-process only; replay returns facts without this field populated.
    launch_claim: UUID | None = Field(default=None, exclude=True, repr=False)

    @model_validator(mode="after")
    def coherent(self) -> Self:
        if self.launch_claim is not None and (
            self.launch_claim != self.record.claim_id
            or self.record.claim_state != "claimed"
            or self.record.launch_intent_recorded is not None
        ):
            raise ValueError("Interactive launch requires a fresh matching claim.")
        return self
