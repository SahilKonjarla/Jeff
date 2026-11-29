"""Launch a reviewed container terminal on its original reserved worker.

The fixed ARM64 guest uses a non-TTY Docker attachment. This path neither
uses nor extends the guarded batch-job (JFG2) channel.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import get_ident
from typing import Literal, Protocol
from uuid import UUID

from pydantic import field_validator

from jeff.application.execution._model import _Model, absolute_path
from jeff.application.execution.guard_execution import GuardedExecutionManifest
from jeff.application.execution.pty_authority import (
    PtyAuthorityOperation,
    PtyAuthorityRecord,
    PtyAuthorityResult,
    PtyManifest,
)
from jeff.application.execution.pty_session import Digest, PtyCancel, PtyRequest, PtySession
from jeff.application.execution.pty_terminal import TerminalAttachment, TerminalEnd
from jeff.domain.execution import AuthorityState

from .pty_admission import PtyHandoffIssuer
from .pty_attach_io import CapturedPtyBootstrapIO, InteractiveCapture
from .pty_bootstrap import ControllerPtyBootstrap
from .pty_terminal_io import CapturedTerminalLane
from .pty_worker_session import PtyWorkerSession


class PtyLaunchCall(_Model):
    request_id: UUID
    project_id: UUID
    canonical_root: Path
    approval_id: UUID
    reviewed_digest: Digest
    job_manifest: GuardedExecutionManifest

    @field_validator("canonical_root")
    @classmethod
    def root(cls, value: Path) -> Path:
        return absolute_path(value)


class PtyLaunchResult(_Model):
    request_id: UUID
    outcome: Literal["refused", "unknown", "bootstrap_sent"]
    job_id: UUID | None = None


class PtyLaunchJournal(Protocol):
    def pty_authority(
        self, operation: PtyAuthorityOperation, *, deadline: float
    ) -> PtyAuthorityResult: ...

    def record_launch_intent(self, claim: PtyAuthorityResult, *, deadline: float) -> None:
        """Durably bind this launch before dispatch; do not accept a historical result."""
        ...


class InteractiveLaunchBackend(Protocol):
    def verify(
        self,
        manifest: PtyManifest,
        job: GuardedExecutionManifest,
        *,
        deadline: float,
    ) -> str:
        """Verify the exact job policy and interactive guard; never dispatch JFG2 here."""
        ...

    def capture_slot(self) -> InteractiveCapture:
        """Create an empty owner-local slot. No runtime I/O or discovery."""
        ...

    def open_non_tty(
        self,
        capture: InteractiveCapture,
        claim: PtyAuthorityResult,
        job: GuardedExecutionManifest,
        *,
        deadline: float,
    ) -> None:
        """Use this slot before dispatch so uncertain results retain the original handles."""
        ...

    def verify_attachment(
        self,
        capture: InteractiveCapture,
        record: PtyAuthorityRecord,
        job: GuardedExecutionManifest,
        *,
        deadline: float,
    ) -> None:
        """Check the original non-TTY attachment and pinned interactive guard or refuse."""
        ...

    def finish_owned(
        self,
        capture: InteractiveCapture,
        record: PtyAuthorityRecord,
        job: GuardedExecutionManifest,
        code: int,
        *,
        deadline: float,
    ) -> TerminalEnd: ...

    def stop_owned(
        self,
        capture: InteractiveCapture,
        record: PtyAuthorityRecord,
        job: GuardedExecutionManifest,
        *,
        deadline: float,
    ) -> bool:
        """Persist stop intent and verify exact owned cleanup; True requires durable confirmation."""
        ...


class PtyLaunchController:
    """Run once per worker-owned attempt; retain uncertain capture without mutating it."""

    def __init__(
        self,
        journal: PtyLaunchJournal,
        backend: InteractiveLaunchBackend,
        owner: UUID,
        *,
        clock_ms: Callable[[], int],
    ) -> None:
        self._journal, self._backend, self._owner = journal, backend, owner
        self._clock_ms = clock_ms
        self._worker = get_ident()
        self._used = False
        self._capture: InteractiveCapture | None = None
        self._live: tuple[PtyAuthorityRecord, GuardedExecutionManifest] | None = None
        self._stop_spent = False
        self._terminal_spent = False

    def start(self, call: PtyLaunchCall, *, deadline_ms: int) -> PtyLaunchResult:
        """Claim once and send bootstrap; the worker must still observe readiness."""

        def reply(
            outcome: Literal["refused", "unknown", "bootstrap_sent"], job_id: UUID | None = None
        ) -> PtyLaunchResult:
            return PtyLaunchResult(request_id=call.request_id, outcome=outcome, job_id=job_id)

        if get_ident() != self._worker or self._used:
            return reply("refused")
        self._used = True
        last = -1

        def budget() -> None:
            nonlocal last
            now = self._clock_ms()
            if (
                type(now) is not int
                or type(deadline_ms) is not int
                or not max(0, last) <= now < deadline_ms <= 2**63 - 1
            ):
                raise ValueError("Interactive launch deadline unavailable.")
            last = now

        def operation(kind: Literal["show", "claim"]) -> PtyAuthorityOperation:
            return PtyAuthorityOperation(
                operation=kind,
                request_id=call.request_id,
                project_id=call.project_id,
                canonical_root=call.canonical_root,
                owner_instance_id=self._owner,
                approval_id=call.approval_id,
                current_manifest_digest=call.reviewed_digest if kind == "claim" else None,
            )

        try:
            budget()
            deadline = deadline_ms / 1000  # Same monotonic clock epoch as the writer.
            reviewed = self._journal.pty_authority(operation("show"), deadline=deadline).record
            job = GuardedExecutionManifest.model_validate(call.job_manifest.model_dump())
            if not isinstance(reviewed.manifest, PtyManifest):
                return reply("refused")
            grant = reviewed.manifest.grant
            if (
                reviewed.state != AuthorityState.APPROVED
                or reviewed.owner_instance_id != self._owner
                or reviewed.approval_id != call.approval_id
                or (reviewed.project_id, reviewed.canonical_root)
                != (call.project_id, call.canonical_root)
                or reviewed.manifest_digest != call.reviewed_digest
                or (job.profile.project_id, job.profile.canonical_root)
                != (call.project_id, call.canonical_root)
                or job.fingerprint != grant.job_manifest_digest
                or job.argv != grant.argv
                or grant.lifetime_ms > job.profile.timeout_seconds * 1000
                or self._backend.verify(reviewed.manifest, job, deadline=deadline)
                != call.reviewed_digest
            ):
                return reply("refused")
            budget()
        except Exception:
            return reply("refused")

        try:
            claim = self._journal.pty_authority(operation("claim"), deadline=deadline)
            if claim.launch_claim is None:
                return reply("refused")
            record = claim.record
            mutable = {"state", "claim_id", "claim_state", "claimed_at_ms"}
            if record.model_dump(exclude=mutable) != reviewed.model_dump(exclude=mutable):
                return reply("unknown", reviewed.job_id)
            issuer = PtyHandoffIssuer(claim)
            budget()
            self._journal.record_launch_intent(claim, deadline=deadline)
            budget()
            capture = self._backend.capture_slot()
            self._capture = capture
            self._backend.open_non_tty(capture, claim, job, deadline=deadline)
            budget()

            def require_verified(actual: InteractiveCapture, end_ms: int) -> None:
                if actual is not capture or end_ms != deadline_ms:
                    raise ValueError("Interactive launch binding changed.")
                budget()
                self._backend.verify_attachment(actual, record, job, deadline=deadline)
                budget()

            require_verified(capture, deadline_ms)
            io = CapturedPtyBootstrapIO(
                capture, clock_ms=self._clock_ms, require_verified=require_verified
            )
            ControllerPtyBootstrap(io, self._clock_ms).send(issuer, deadline_ms=deadline_ms)
        except Exception:
            # Preserve the original slot (including partially opened streams).
            # No replacement, retry, close, or signal on an uncertain outcome.
            return reply("unknown", reviewed.job_id)
        self._live = (record, job)
        return reply("bootstrap_sent", reviewed.job_id)

    def open_worker_session(self, *, deadline_ms: int) -> PtyWorkerSession:
        """Use only the original capture after bootstrap; readiness must still be observed."""
        capture = self._capture
        if (
            get_ident() != self._worker
            or self._terminal_spent
            or self._live is None
            or capture is None
        ):
            raise ValueError("Original PTY capture unavailable.")
        self._terminal_spent = True
        record, job = self._live
        if not isinstance(record.manifest, PtyManifest):
            raise ValueError("Original Docker PTY review unavailable.")
        self._backend.verify_attachment(capture, record, job, deadline=deadline_ms / 1000)
        session = PtySession(
            session_id=record.manifest.session_id,
            owner_instance_id=record.owner_instance_id,
            job_id=record.job_id,
            grant=record.manifest.grant,
        )
        admitted = session.admit(
            session.grant.digest, owner=self._owner, job=record.job_id, now_ms=self._clock_ms()
        )
        lane = CapturedTerminalLane(
            capture,
            clock_ms=self._clock_ms,
            confirm_exit=lambda code, end: self._backend.finish_owned(
                capture,
                record,
                job,
                code,
                deadline=end / 1000,
            ),
            cancel_owned=lambda request, end: self.cancel(request, deadline_ms=end),
        )
        return PtyWorkerSession.open(
            admitted, lane, clock_ms=self._clock_ms, deadline_ms=deadline_ms
        )

    def cancel(self, request: PtyRequest, *, deadline_ms: int) -> TerminalEnd:
        """Worker-only dispatch after the live session has accepted this typed request.

        Never encode cancel on the guest lane or look up a replacement capture.
        """
        unknown = TerminalEnd("unknown")
        if (
            get_ident() != self._worker
            or self._stop_spent
            or self._live is None
            or self._capture is None
            or not isinstance(request.action, PtyCancel)
        ):
            return unknown
        record, job = self._live
        if request.session_id != record.manifest.session_id:
            return unknown
        self._stop_spent = True
        try:
            now = self._clock_ms()
            if (
                type(now) is not int
                or type(deadline_ms) is not int
                or not 0 <= now < deadline_ms <= 2**63 - 1
            ):
                return unknown
            deadline = deadline_ms / 1000
            self._backend.verify_attachment(self._capture, record, job, deadline=deadline)
            if not now <= self._clock_ms() < deadline_ms:
                return unknown
            confirmed = self._backend.stop_owned(self._capture, record, job, deadline=deadline)
            if confirmed is True and now <= self._clock_ms() < deadline_ms:
                return TerminalEnd("cancelled")
        except Exception:
            pass  # Lost stop/commit acknowledgement never permits replay.
        return unknown


@dataclass(frozen=True)
class LaunchedPtyLifetime:
    attachment: TerminalAttachment

    def close(self, *, deadline: float) -> bool:
        facts = self.attachment.session
        if facts.stage in ("exited", "cancelled"):
            return True
        if facts.stage != "active":
            return False
        end = int(deadline * 1000)
        request = PtyRequest(
            session_id=facts.session_id,
            sequence=facts.sequence + 1,
            action=PtyCancel(),
        )
        if self.attachment.submit(request, deadline_ms=end) != "accepted":
            return False
        return self.attachment.receive(deadline_ms=end) == TerminalEnd("cancelled")
