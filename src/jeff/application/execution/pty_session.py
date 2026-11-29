"""Pure policy for the proposed fixed-program PTY; no transport or launch authority."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    Field,
    StrictBytes,
    StrictInt,
    StringConstraints,
    field_validator,
    model_validator,
)

from jeff.domain.execution import fingerprint

from ._model import _Model

Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Rows = Annotated[StrictInt, Field(ge=2, le=80)]
Columns = Annotated[StrictInt, Field(ge=10, le=240)]
Millis = Annotated[StrictInt, Field(ge=0, le=2**63 - 1)]
Stage = Literal["pending", "active", "stopping", "exited", "cancelled", "unknown"]
FIXTURE_ARGV = ("/usr/local/bin/python", "-I", "-B", "/opt/jeff/pty_fixture.py")


class PtyGrant(_Model):
    """Review binds the normal job constraints plus a separately qualified PTY backend."""

    job_manifest_digest: Digest
    pty_backend_digest: Digest
    argv: tuple[str, ...] = FIXTURE_ARGV
    input_budget: StrictInt = Field(default=1024, ge=1, le=4096)
    resize_budget: StrictInt = Field(default=8, ge=0, le=32)
    lifetime_ms: StrictInt = Field(default=30000, ge=1000, le=60000)
    rows: Rows = 24
    columns: Columns = 80

    @field_validator("argv")
    @classmethod
    def fixture_only(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != FIXTURE_ARGV:
            raise ValueError("Only the fixed PTY fixture is in scope.")
        return value

    @property
    def digest(self) -> str:
        return fingerprint(self.model_dump(mode="json"))


class NativeTerminalGrant(_Model):
    """Live budget projection for the separately reviewed native fixture."""

    kind: Literal["native_pty_fixture_v1"] = "native_pty_fixture_v1"
    manifest_digest: Digest
    input_budget: StrictInt = Field(default=256, ge=256, le=256)
    resize_budget: StrictInt = Field(default=8, ge=8, le=8)
    lifetime_ms: StrictInt = Field(default=15000, ge=15000, le=15000)
    rows: Rows = 24
    columns: Columns = 80

    @property
    def digest(self) -> str:
        return fingerprint(self.model_dump(mode="json"))


class PtyInput(_Model):
    kind: Literal["input"] = "input"
    data: StrictBytes = Field(min_length=1, max_length=128)

    @field_validator("data")
    @classmethod
    def fixture_input(cls, value: bytes) -> bytes:
        if any(value_byte != 10 and not 32 <= value_byte <= 126 for value_byte in value):
            raise ValueError("The fixture accepts printable ASCII and LF only.")
        return value


class PtyResize(_Model):
    kind: Literal["resize"] = "resize"
    rows: Rows
    columns: Columns


class PtyCancel(_Model):
    kind: Literal["cancel"] = "cancel"


class PtyRequest(_Model):
    session_id: UUID
    sequence: StrictInt = Field(ge=1, le=8192)
    action: Annotated[PtyInput | PtyResize | PtyCancel, Field(discriminator="kind")]


class PtySession(_Model):
    """Session facts only. The caller must hold a live controller for the exact job."""

    session_id: UUID
    owner_instance_id: UUID
    job_id: UUID
    grant: PtyGrant | NativeTerminalGrant
    stage: Stage = "pending"
    admitted_at_ms: Millis | None = None
    observed_at_ms: Millis | None = None
    sequence: StrictInt = Field(default=0, ge=0, le=8192)
    input_used: StrictInt = Field(default=0, ge=0)
    resizes_used: StrictInt = Field(default=0, ge=0)
    exit_code: StrictInt | None = Field(default=None, ge=0, le=255)

    @model_validator(mode="after")
    def coherent(self) -> Self:
        if (
            self.input_used > self.grant.input_budget
            or self.resizes_used > self.grant.resize_budget
            or self.sequence < self.resizes_used + bool(self.input_used)
            or self.sequence > self.input_used + self.resizes_used + 1
            or (self.stage == "exited") != (self.exit_code is not None)
        ):
            raise ValueError("Invalid PTY session facts.")
        if self.stage == "pending":
            if any((self.sequence, self.input_used, self.resizes_used)) or (
                self.admitted_at_ms is not None or self.observed_at_ms is not None
            ):
                raise ValueError("Pending sessions cannot assert live observations.")
        elif (
            self.admitted_at_ms is None
            or self.observed_at_ms is None
            or self.observed_at_ms < self.admitted_at_ms
        ):
            raise ValueError("Admitted sessions require a monotonic clock anchor.")
        return self

    def _update(self, **fields: object) -> Self:
        return type(self).model_validate(self.model_dump() | fields)

    def admit(self, reviewed_digest: str, *, owner: UUID, job: UUID, now_ms: int) -> Self:
        """Record an externally confirmed fresh admission; this does not claim a job."""
        if self.stage != "pending" or (owner, job, reviewed_digest) != (
            self.owner_instance_id,
            self.job_id,
            self.grant.digest,
        ):
            raise ValueError("PTY admission does not match the reviewed owner and job.")
        return self._update(stage="active", admitted_at_ms=now_ms, observed_at_ms=now_ms)

    def _check_clock(self, now_ms: int) -> int:
        if (
            self.admitted_at_ms is None
            or self.observed_at_ms is None
            or type(now_ms) is not int
            or now_ms < self.observed_at_ms
        ):
            raise ValueError("PTY clock is unconfirmed.")
        return now_ms - self.admitted_at_ms

    def accept(self, request: PtyRequest, *, now_ms: int) -> Self:
        """Validate one request; persist the returned counter before dispatching the effect."""
        request = PtyRequest.model_validate(request.model_dump())
        if self.stage != "active" or request.session_id != self.session_id:
            raise ValueError("PTY is not accepting requests for this session.")
        elapsed = self._check_clock(now_ms)
        if request.sequence != self.sequence + 1:
            raise ValueError("PTY request sequence does not match; do not replay.")
        common = {"sequence": request.sequence, "observed_at_ms": now_ms}
        action = request.action
        if isinstance(action, PtyCancel):
            return self._update(stage="stopping", **common)
        if elapsed >= self.grant.lifetime_ms:
            raise ValueError("PTY lifetime elapsed; only cancellation is accepted.")
        if isinstance(action, PtyInput):
            return self._update(input_used=self.input_used + len(action.data), **common)
        return self._update(resizes_used=self.resizes_used + 1, **common)

    def finish(
        self,
        outcome: Literal["exited", "cancelled", "unknown"],
        *,
        now_ms: int,
        exit_code: int | None = None,
    ) -> Self:
        """Record a controller observation; cancellation requested is not cancellation proven."""
        self._check_clock(now_ms)
        if (
            self.stage not in ("active", "stopping")
            or outcome not in ("exited", "cancelled", "unknown")
            or (outcome == "cancelled" and self.stage != "stopping")
        ):
            raise ValueError("Invalid PTY terminal observation.")
        return self._update(stage=outcome, observed_at_ms=now_ms, exit_code=exit_code)
