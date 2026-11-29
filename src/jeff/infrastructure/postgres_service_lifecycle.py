"""Service journal statements executed by the existing PostgreSQL writer."""

import time
from typing import TYPE_CHECKING
from uuid import UUID

from jeff.application.compose_lifecycle import (
    ExistingServiceAction,
    ServiceAttempt,
    ServiceAuthorityOperation,
    ServiceAuthorityRecord,
    ServiceAuthorityResult,
    ServiceBuild,
    ServiceEvent,
    ServiceImagePull,
    ServiceRemove,
    ServiceRestart,
    ServiceStart,
    ServiceStop,
    append_service_event,
    stop_matches_start,
)
from jeff.application.execution import ReviewFault
from jeff.application.storage import StorageFault
from jeff.domain.projects import Project

from .postgres_execution import TTL_MS, decide, find_service_authority, save_authority

if TYPE_CHECKING:
    from .postgres_storage import Connection, PostgresStorage

SERVICE_DDL = (
    "CREATE TABLE jeff_proof.service_attempts (job_id uuid PRIMARY KEY, "
    "claim_id uuid UNIQUE NOT NULL REFERENCES jeff_proof.authorities(claim_id), "
    "start_job_id uuid UNIQUE REFERENCES jeff_proof.service_attempts(job_id), "
    "attempt jsonb NOT NULL, phase text NOT NULL "
    "CONSTRAINT service_attempts_phase_check_v4 "
    "CHECK (phase IN ('intent','created','running','stopped','removed',"
    "'container_removed','acquired','built','unknown')))",
    "CREATE TABLE jeff_proof.service_events (job_id uuid NOT NULL "
    "REFERENCES jeff_proof.service_attempts(job_id), ordinal smallint NOT NULL "
    "CHECK (ordinal BETWEEN 1 AND 3), event jsonb NOT NULL, PRIMARY KEY (job_id,ordinal))",
)


SERVICE_REMOVAL_DDL = (
    "ALTER TABLE jeff_proof.service_attempts DROP CONSTRAINT service_attempts_phase_check, "
    "ADD CONSTRAINT service_attempts_phase_check_v2 "
    "CHECK (phase IN ('intent','created','running','stopped','removed',"
    "'container_removed','unknown'))"
)


SERVICE_PULL_DDL = (
    "ALTER TABLE jeff_proof.service_attempts DROP CONSTRAINT service_attempts_phase_check_v2, "
    "ADD CONSTRAINT service_attempts_phase_check_v3 "
    "CHECK (phase IN ('intent','created','running','stopped','removed',"
    "'container_removed','acquired','unknown'))"
)


SERVICE_BUILD_DDL = (
    "ALTER TABLE jeff_proof.service_attempts DROP CONSTRAINT service_attempts_phase_check_v3, "
    "ADD CONSTRAINT service_attempts_phase_check_v4 "
    "CHECK (phase IN ('intent','created','running','stopped','removed',"
    "'container_removed','acquired','built','unknown'))"
)


def require_build_schema(connection: "Connection") -> None:
    _require_phase_schema(connection, ("service_attempts_phase_check_v4",))


def require_pull_schema(connection: "Connection") -> None:
    _require_phase_schema(
        connection, ("service_attempts_phase_check_v3", "service_attempts_phase_check_v4")
    )


def _require_removal_schema(connection: "Connection") -> None:
    _require_phase_schema(
        connection,
        (
            "service_attempts_phase_check_v2",
            "service_attempts_phase_check_v3",
            "service_attempts_phase_check_v4",
        ),
    )


def _require_phase_schema(connection: "Connection", names: tuple[str, ...]) -> None:
    if connection.execute(
        "SELECT 1 FROM pg_constraint WHERE conrelid=to_regclass('jeff_proof.service_attempts') "
        "AND conname::text=ANY(%s) AND convalidated",
        (list(names),),
    ).fetchone() != (1,):
        raise StorageFault("storage_unrecognized")


def provision(storage: "PostgresStorage", *, deadline: float) -> None:
    with storage._transaction(deadline, write=True) as connection:
        for statement in SERVICE_DDL:
            connection.execute(statement)


def authority(
    storage: "PostgresStorage", operation: ServiceAuthorityOperation, *, deadline: float
) -> ServiceAuthorityResult:
    mono = time.monotonic()
    now = time.time_ns() // 1_000_000
    with storage._transaction(deadline, write=operation.operation != "show") as connection:
        if operation.operation == "propose" and connection.execute(
            "SELECT to_regclass('jeff_proof.service_attempts') IS NOT NULL "
            "AND to_regclass('jeff_proof.service_events') IS NOT NULL"
        ).fetchone() != (True,):
            raise StorageFault("storage_unrecognized")
        if isinstance(operation.manifest, ServiceBuild):
            require_build_schema(connection)
        elif isinstance(operation.manifest, ServiceImagePull):
            require_pull_schema(connection)
        result, fresh = decide(
            connection,
            operation,
            storage.instance_id,
            now,
            live_proposals={key for key, end in storage._proposal_deadlines.items() if mono < end},
        )
    if fresh and operation.operation == "propose":
        storage._proposal_deadlines[result.approval_id] = mono + TTL_MS / 1000
    if fresh and operation.operation == "claim":
        assert result.claim_id is not None
        storage._launch_claims.add(result.claim_id)
        return ServiceAuthorityResult(record=result, launch_claim=result.claim_id)
    return ServiceAuthorityResult(record=result)


def record(
    storage: "PostgresStorage", attempt: ServiceAttempt, event: ServiceEvent, *, deadline: float
) -> None:
    with storage._transaction(deadline, write=True) as connection:
        live = find_service_authority(connection, attempt.claim_id, by_claim=True)
        now = time.time_ns() // 1_000_000
        append_service_event_transaction(
            connection,
            attempt,
            event,
            storage.instance_id,
            storage._launch_claims,
            allow_intent=(
                time.monotonic() < storage._proposal_deadlines.get(live.approval_id, 0)
                and live.created_at_ms <= now < live.expires_at_ms
            ),
        )
    if event.phase in (
        "running",
        "stopped",
        "removed",
        "container_removed",
        "acquired",
        "built",
        "unknown",
    ):
        storage._launch_claims.discard(attempt.claim_id)


def _attempt(record: ServiceAuthorityRecord) -> ServiceAttempt:
    if record.claim_id is None:
        raise ReviewFault("execution_conflict")
    return ServiceAttempt(
        job_id=record.job_id,
        claim_id=record.claim_id,
        worker_instance_id=record.owner_instance_id,
        manifest=record.manifest,
        reviewed_digest=record.manifest_digest,
    )


def _history(connection: "Connection", job_id: UUID) -> tuple[ServiceEvent, ...]:
    rows = connection.execute(
        "SELECT ordinal,event FROM jeff_proof.service_events WHERE job_id=%s "
        "ORDER BY ordinal LIMIT 4",
        (job_id,),
    ).fetchall()
    if len(rows) > 3 or [row[0] for row in rows] != list(range(1, len(rows) + 1)):
        raise ReviewFault("execution_conflict")
    return tuple(ServiceEvent.model_validate(row[1]) for row in rows)


def stop_manifest(
    storage: "PostgresStorage",
    project: Project,
    job_id: UUID,
    *,
    deadline: float,
    restart: bool = False,
    remove: bool = False,
) -> ExistingServiceAction:
    with storage._transaction(deadline, write=False) as connection:
        if connection.execute(
            "SELECT to_regclass('jeff_proof.service_attempts') IS NOT NULL "
            "AND to_regclass('jeff_proof.service_events') IS NOT NULL"
        ).fetchone() != (True,):
            raise StorageFault("storage_unrecognized")
        row = connection.execute(
            "SELECT attempt,phase FROM jeff_proof.service_attempts WHERE job_id=%s", (job_id,)
        ).fetchone()
        if row is None:
            raise ReviewFault("execution_not_found")
        source = ServiceAttempt.model_validate(row[0])
        target = source.manifest.target
        if (target.project_id, target.root) != (project.project_id, project.root):
            raise ReviewFault("execution_not_found")
        if not isinstance(source.manifest, ServiceStart) or row[1] != "running":
            raise ReviewFault("execution_conflict")
        history = _history(connection, job_id)
        if not history or history[-1].resources is None:
            raise ReviewFault("execution_conflict")
        identity = dict(
            target=target,
            start_job_id=job_id,
            start_manifest_digest=source.reviewed_digest,
            resources=history[-1].resources,
        )
        if remove:
            _require_removal_schema(connection)
            stopped = connection.execute(
                "SELECT job_id,attempt,phase FROM jeff_proof.service_attempts "
                "WHERE start_job_id=%s",
                (job_id,),
            ).fetchone()
            if stopped is None or stopped[2] != "stopped":
                raise ReviewFault("execution_conflict")
            proposed_remove = ServiceRemove.model_validate(
                identity
                | {
                    "stop_job_id": stopped[0],
                    "stop_manifest_digest": ServiceAttempt.model_validate(
                        stopped[1]
                    ).reviewed_digest,
                }
            )
            validate_new_stop(connection, proposed_remove)
            return proposed_remove
        proposed = (
            ServiceRestart.model_validate(identity | {"original": source.manifest})
            if restart
            else ServiceStop.model_validate(identity)
        )
        validate_new_stop(connection, proposed)
        return proposed


def validate_new_stop(connection: "Connection", stop: ExistingServiceAction) -> None:
    row = connection.execute(
        "SELECT attempt,phase FROM jeff_proof.service_attempts WHERE job_id=%s",
        (stop.start_job_id,),
    ).fetchone()
    if row is None or row[1] != "running":
        raise ReviewFault("execution_conflict")
    start = ServiceAttempt.model_validate(row[0])
    record = find_service_authority(connection, start.claim_id, by_claim=True)
    if (
        record.claim_state != "finished"
        or start != _attempt(record)
        or not stop_matches_start(stop, start, _history(connection, start.job_id))
    ):
        raise ReviewFault("execution_conflict")
    reference = stop.start_job_id
    if isinstance(stop, ServiceRemove):
        _require_removal_schema(connection)
        row = connection.execute(
            "SELECT job_id,attempt,phase FROM jeff_proof.service_attempts WHERE start_job_id=%s",
            (reference,),
        ).fetchone()
        if row is None or (row[0], row[2]) != (stop.stop_job_id, "stopped"):
            raise ReviewFault("execution_conflict")
        stopped = ServiceAttempt.model_validate(row[1])
        confirmed = find_service_authority(connection, stopped.claim_id, by_claim=True)
        history = _history(connection, stop.stop_job_id)
        if (
            stopped.job_id != stop.stop_job_id
            or stopped.manifest != stop.stop
            or stopped.reviewed_digest != stop.stop_manifest_digest
            or confirmed.claim_state != "finished"
            or _attempt(confirmed) != stopped
            or history
            != (
                ServiceEvent(phase="intent"),
                ServiceEvent(phase="stopped", resources=stop.resources),
            )
        ):
            raise ReviewFault("execution_conflict")
        reference = stop.stop_job_id
    if (
        connection.execute(
            "SELECT 1 FROM jeff_proof.service_attempts WHERE start_job_id=%s", (reference,)
        ).fetchone()
        is not None
    ):
        raise ReviewFault("execution_conflict")


def append_service_event_transaction(
    connection: "Connection",
    attempt: ServiceAttempt,
    event: ServiceEvent,
    owner: UUID,
    confirmed: set[UUID],
    *,
    allow_intent: bool,
) -> None:
    """Append a phase and advance its claim in the same writer transaction.

    The in-memory confirmation set gates updates; a matching database row is
    not enough to resume after restart. The phase-schema checks never run DDL.
    """
    if attempt.worker_instance_id != owner or attempt.claim_id not in confirmed:
        raise ReviewFault("execution_conflict")
    live = find_service_authority(connection, attempt.claim_id, by_claim=True)
    if live.claim_state != "claimed" or _attempt(live) != attempt:
        raise ReviewFault("execution_conflict")
    row = connection.execute(
        "SELECT attempt,phase FROM jeff_proof.service_attempts WHERE job_id=%s",
        (attempt.job_id,),
    ).fetchone()
    history = _history(connection, attempt.job_id) if row is not None else ()
    if row is not None and (
        ServiceAttempt.model_validate(row[0]) != attempt
        or not history
        or row[1] != history[-1].phase
    ):
        raise ReviewFault("execution_conflict")
    try:
        updated = append_service_event(attempt, history, event)
    except ValueError:
        raise ReviewFault("execution_conflict") from None
    if event.phase == "intent":
        if not allow_intent:
            raise ReviewFault("execution_expired")
        action = attempt.manifest
        if isinstance(action, ServiceBuild):
            require_build_schema(connection)
        elif isinstance(action, ServiceImagePull):
            require_pull_schema(connection)
        elif not isinstance(action, ServiceStart):
            validate_new_stop(connection, action)
        # The unique reference reserves the terminal stop only. Restart provenance
        # remains in the immutable reviewed manifest and is verified above.
        stop_source = (
            action.stop_job_id
            if isinstance(action, ServiceRemove)
            else action.start_job_id
            if isinstance(action, ServiceStop)
            else None
        )
        connection.execute(
            "INSERT INTO jeff_proof.service_attempts VALUES (%s,%s,%s,%s::jsonb,%s)",
            (attempt.job_id, attempt.claim_id, stop_source, attempt.model_dump_json(), event.phase),
        )
    else:
        connection.execute(
            "UPDATE jeff_proof.service_attempts SET phase=%s WHERE job_id=%s",
            (event.phase, attempt.job_id),
        )
    connection.execute(
        "INSERT INTO jeff_proof.service_events VALUES (%s,%s,%s::jsonb)",
        (attempt.job_id, len(updated), event.model_dump_json()),
    )
    if event.phase in (
        "running",
        "stopped",
        "removed",
        "container_removed",
        "acquired",
        "built",
        "unknown",
    ):
        terminal = ServiceAuthorityRecord.model_validate(
            live.model_dump()
            | {
                "claim_state": "unknown"
                if event.phase in ("unknown", "container_removed")
                else "finished"
            }
        )
        save_authority(connection, terminal)
