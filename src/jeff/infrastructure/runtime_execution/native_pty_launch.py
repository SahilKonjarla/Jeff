"""Connect a reviewed native launch to the shared worker and terminal contract."""

import time
from typing import Literal, Protocol
from uuid import UUID

from jeff.application.execution.native_pty import (
    NativePtyLaunchCall,
    NativePtyManifest,
    NativePtySettings,
)
from jeff.application.execution.pty_authority import PtyAuthorityOperation, PtyAuthorityResult
from jeff.application.execution.pty_session import NativeTerminalGrant, PtySession
from jeff.domain.execution import AuthorityState
from jeff.infrastructure.runtime_pty_reservation import PtyLaunchRefused

from .native_pty_artifact import NativePtyFault, verify_native_bundle
from .native_pty_child import NativePtyChild
from .pty_launch import LaunchedPtyLifetime, PtyLaunchJournal
from .pty_worker_session import PtyWorkerSession


class NativeAuthorityJournal(PtyLaunchJournal, Protocol):
    def record_native_pty_control(
        self,
        claim: PtyAuthorityResult,
        pid: int,
        phase: Literal["started", "intent", "cancelled", "exited"],
        *,
        deadline: float,
        exit_code: int | None = None,
    ) -> None: ...


class _ChildJournal:
    def __init__(self, journal: NativeAuthorityJournal, claim: PtyAuthorityResult) -> None:
        self._journal, self._claim = journal, claim
        self._pid: int | None = None

    def _same(self, job: UUID, claim: UUID) -> None:
        if (job, claim) != (self._claim.record.job_id, self._claim.launch_claim):
            raise NativePtyFault("Native terminal journal binding changed.")

    def launch_intent(
        self, job: UUID, claim: UUID, manifest: NativePtyManifest, *, deadline: float
    ) -> None:
        self._same(job, claim)
        if manifest != self._claim.record.manifest:
            raise NativePtyFault("Native terminal manifest changed.")
        self._journal.record_launch_intent(self._claim, deadline=deadline)

    def child_started(self, job: UUID, claim: UUID, pid: int, *, deadline: float) -> None:
        self._same(job, claim)
        self._journal.record_native_pty_control(self._claim, pid, "started", deadline=deadline)
        self._pid = pid

    def _control(
        self,
        job: UUID,
        claim: UUID,
        phase: Literal["intent", "cancelled", "exited"],
        *,
        deadline: float,
        exit_code: int | None = None,
    ) -> None:
        self._same(job, claim)
        if self._pid is None:
            raise NativePtyFault("Native terminal child birth is unconfirmed.")
        self._journal.record_native_pty_control(
            self._claim, self._pid, phase, deadline=deadline, exit_code=exit_code
        )

    def stop_intent(self, job: UUID, claim: UUID, *, deadline: float) -> None:
        self._control(job, claim, "intent", deadline=deadline)

    def cancelled(self, job: UUID, claim: UUID, *, deadline: float) -> None:
        self._control(job, claim, "cancelled", deadline=deadline)

    def exited(self, job: UUID, claim: UUID, code: int, *, deadline: float) -> None:
        self._control(job, claim, "exited", deadline=deadline, exit_code=code)


def open_reviewed_native_pty(
    settings: NativePtySettings,
    journal: NativeAuthorityJournal,
    owner: UUID,
    call: NativePtyLaunchCall,
    *,
    deadline: float,
) -> LaunchedPtyLifetime:
    """Bind a fresh claim to the installed bundle and reviewed launch context.

    Run on the reserved worker only. Legacy reviews with no launch context can
    still be inspected, but cannot authorize a child. Failures after a fresh
    claim must not be reported as a clean prelaunch refusal.
    """

    def request(kind: Literal["show", "claim"]) -> PtyAuthorityOperation:
        return PtyAuthorityOperation(
            operation=kind,
            request_id=call.request_id,
            project_id=call.project_id,
            canonical_root=call.canonical_root,
            owner_instance_id=owner,
            approval_id=call.approval_id,
            current_manifest_digest=call.reviewed_digest if kind == "claim" else None,
        )

    try:
        reviewed = journal.pty_authority(request("show"), deadline=deadline).record
        manifest = reviewed.manifest
        if (
            reviewed.state != AuthorityState.APPROVED
            or reviewed.owner_instance_id != owner
            or reviewed.approval_id != call.approval_id
            or reviewed.manifest_digest != call.reviewed_digest
            or (reviewed.project_id, reviewed.canonical_root)
            != (call.project_id, call.canonical_root)
            or not isinstance(manifest, NativePtyManifest)
            or manifest.artifact != settings.artifact
            or manifest.launch_context != settings.launch_context
        ):
            raise PtyLaunchRefused
        verify_native_bundle(settings.bundle, settings.artifact, deadline=deadline)
    except Exception:
        raise PtyLaunchRefused from None
    claim = journal.pty_authority(request("claim"), deadline=deadline)
    if claim.launch_claim is None:
        raise PtyLaunchRefused
    fields = {"state", "claim_id", "claim_state", "claimed_at_ms"}
    if claim.record.model_dump(exclude=fields) != reviewed.model_dump(exclude=fields):
        raise NativePtyFault("Native terminal claim unconfirmed.")
    child = NativePtyChild(
        settings.bundle, settings.artifact, settings.workspace, _ChildJournal(journal, claim)
    )
    child.start(manifest, reviewed.job_id, claim.launch_claim, deadline=deadline)
    grant = NativeTerminalGrant(
        manifest_digest=manifest.digest, rows=manifest.rows, columns=manifest.columns
    )
    session = PtySession(
        session_id=manifest.session_id, owner_instance_id=owner, job_id=reviewed.job_id, grant=grant
    )

    def clock() -> int:
        return time.monotonic_ns() // 1_000_000

    admitted = session.admit(grant.digest, owner=owner, job=reviewed.job_id, now_ms=clock())
    return LaunchedPtyLifetime(
        PtyWorkerSession.open(
            admitted,
            child.terminal_lane(manifest.session_id),
            clock_ms=clock,
            deadline_ms=int(deadline * 1000),
        )
    )
