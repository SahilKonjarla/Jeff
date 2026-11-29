"""Interactive authority on the existing PostgreSQL writer; no dispatch or DDL."""

import time
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid4

from jeff.application.execution import ReviewFault
from jeff.application.execution.native_pty import NativePtyManifest
from jeff.application.execution.pty_authority import (
    PtyAuthorityOperation,
    PtyAuthorityRecord,
    PtyAuthorityResult,
    PtyContainerBirth,
    PtyManifest,
)
from jeff.domain.execution import AuthorityState

from .postgres_execution import TTL_MS, decide, find_pty_authority, save_authority

if TYPE_CHECKING:
    from .postgres_storage import PostgresStorage


def propose(operation: PtyAuthorityOperation, owner: UUID, now_ms: int) -> PtyAuthorityRecord:
    manifest = operation.manifest
    if manifest is None or (manifest.project_id, manifest.canonical_root, manifest.digest) != (
        operation.project_id,
        operation.canonical_root,
        operation.current_manifest_digest,
    ):
        raise ReviewFault("execution_target_mismatch")
    return PtyAuthorityRecord(
        proposal_id=uuid4(),
        approval_id=uuid4(),
        job_id=uuid4(),
        project_id=operation.project_id,
        canonical_root=operation.canonical_root,
        owner_instance_id=owner,
        manifest=manifest,
        manifest_digest=manifest.digest,
        state=AuthorityState.PENDING,
        created_at_ms=now_ms,
        expires_at_ms=now_ms + TTL_MS,
    )


def pty_authority(
    storage: "PostgresStorage", operation: PtyAuthorityOperation, *, deadline: float
) -> PtyAuthorityResult:
    mono = time.monotonic()
    now_ms = time.time_ns() // 1_000_000
    with storage._transaction(deadline, write=operation.operation != "show") as connection:
        record, fresh = decide(
            connection,
            operation,
            storage.instance_id,
            now_ms,
            live_proposals={key for key, end in storage._proposal_deadlines.items() if mono < end},
        )
    # A failed or uncertain commit never reaches the handoff below. This claim
    # is not registered as a guarded command launch capability.
    if fresh and operation.operation == "propose":
        storage._proposal_deadlines[record.approval_id] = mono + TTL_MS / 1000
    result = PtyAuthorityResult(
        record=record,
        launch_claim=record.claim_id if fresh and operation.operation == "claim" else None,
    )
    if result.launch_claim is not None:
        storage._pty_launch_claim = result
    return result


def record_launch_intent(
    storage: "PostgresStorage",
    claim: PtyAuthorityResult,
    *,
    deadline: float,
) -> None:
    """Commit a one-shot intent against the full persisted review and claim."""
    if claim is not storage._pty_launch_claim or claim.launch_claim is None:
        raise ReviewFault("execution_conflict")
    # Spend the original writer-local capability even on rollback or a lost ack.
    storage._pty_launch_claim = None
    record = claim.record
    with storage._transaction(deadline, write=True) as connection:
        current = find_pty_authority(connection, record.approval_id)
        if (
            current != record
            or current.launch_intent_recorded is not None
            or current.claim_state != "claimed"
            or current.claim_id != claim.launch_claim
            or current.owner_instance_id != storage.instance_id
        ):
            raise ReviewFault("execution_conflict")
        now = time.time_ns() // 1_000_000
        if (
            current.claimed_at_ms is None
            or not current.claimed_at_ms <= now < current.expires_at_ms
            or time.monotonic() >= storage._proposal_deadlines.get(current.approval_id, 0)
        ):
            raise ReviewFault("execution_expired")
        intent = PtyAuthorityRecord.model_validate(
            current.model_dump() | {"launch_intent_recorded": True}
        )
        save_authority(connection, intent)
    storage._pty_stop_claim = claim
    storage._pty_control_record = intent


def record_control(
    storage: "PostgresStorage",
    claim: PtyAuthorityResult,
    birth: PtyContainerBirth,
    phase: Literal["created", "intent", "cancelled", "remove_intent", "exited"],
    *,
    deadline: float,
    exit_code: int | None = None,
) -> None:
    """Bind an observed original birth, then acknowledge stop intent and cleanup in order."""
    expected = storage._pty_control_record
    if (
        claim is not storage._pty_stop_claim
        or expected is None
        or not isinstance(expected.manifest, PtyManifest)
    ):
        raise ReviewFault("execution_conflict")
    birth = PtyContainerBirth.model_validate(birth.model_dump())
    change: dict[str, object]
    if phase in ("created", "intent", "cancelled") and (
        exit_code is not None or expected.exit_phase is not None
    ):
        raise ReviewFault("execution_conflict")
    if phase == "created" and expected.container_birth is None:
        change = {"container_birth": birth}
    elif phase == "intent" and expected.container_birth == birth and expected.stop_phase is None:
        change = {"stop_phase": "intent"}
    elif (
        phase == "cancelled"
        and expected.container_birth == birth
        and expected.stop_phase == "intent"
    ):
        change = {"stop_phase": "cancelled", "claim_state": "finished"}
    elif (
        phase in ("remove_intent", "exited")
        and expected.container_birth == birth
        and expected.stop_phase is None
        and type(exit_code) is int
        and 0 <= exit_code <= 255
        and (
            (phase == "remove_intent" and expected.exit_phase is None)
            or (
                phase == "exited"
                and expected.exit_phase == "remove_intent"
                and expected.exit_code == exit_code
            )
        )
    ):
        change = {"exit_phase": phase, "exit_code": exit_code}
        if phase == "exited":
            change["claim_state"] = "finished"
    else:
        raise ReviewFault("execution_conflict")
    _commit_control(storage, claim, expected, change, phase in ("cancelled", "exited"), deadline)


def record_native_control(
    storage: "PostgresStorage",
    claim: PtyAuthorityResult,
    pid: int,
    phase: Literal["started", "intent", "cancelled", "exited"],
    *,
    deadline: float,
    exit_code: int | None = None,
) -> None:
    expected = storage._pty_control_record
    if (
        claim is not storage._pty_stop_claim
        or expected is None
        or not isinstance(expected.manifest, NativePtyManifest)
        or type(pid) is not int
        or not 1 <= pid <= 2**31 - 1
        or (exit_code is not None) != (phase == "exited")
    ):
        raise ReviewFault("execution_conflict")
    if phase == "started" and expected.native_pid is None:
        change: dict[str, object] = {"native_pid": pid}
    elif expected.native_pid != pid or expected.exit_phase is not None:
        raise ReviewFault("execution_conflict")
    elif phase == "intent" and expected.stop_phase is None:
        change = {"stop_phase": "intent"}
    elif phase == "cancelled" and expected.stop_phase == "intent":
        change = {"stop_phase": "cancelled", "claim_state": "finished"}
    elif (
        phase == "exited"
        and expected.stop_phase is None
        and type(exit_code) is int
        and 0 <= exit_code <= 255
    ):
        change = {"exit_phase": "exited", "exit_code": exit_code, "claim_state": "finished"}
    else:
        raise ReviewFault("execution_conflict")
    _commit_control(storage, claim, expected, change, phase in ("cancelled", "exited"), deadline)


def _commit_control(
    storage: "PostgresStorage",
    claim: PtyAuthorityResult,
    expected: PtyAuthorityRecord,
    change: dict[str, object],
    terminal: bool,
    deadline: float,
) -> None:
    # Do not reissue a write whose commit may have reached PostgreSQL.
    storage._pty_stop_claim = None
    storage._pty_control_record = None
    with storage._transaction(deadline, write=True) as connection:
        current = find_pty_authority(connection, expected.approval_id)
        if current != expected or current.owner_instance_id != storage.instance_id:
            raise ReviewFault("execution_conflict")
        updated = PtyAuthorityRecord.model_validate(current.model_dump() | change)
        save_authority(connection, updated)
    if not terminal:
        storage._pty_stop_claim = claim
        storage._pty_control_record = updated
