"""Exercise the shared claim transaction and handoff using a SQL double only."""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import pytest
from test_native_pty import _manifest as _native_manifest
from test_postgres_service_lifecycle import _Database
from test_pty_session import _pending

from jeff.application.execution import ReviewFault
from jeff.application.execution.pty_authority import (
    PtyAuthorityOperation,
    PtyAuthorityResult,
    PtyContainerBirth,
    PtyManifest,
)
from jeff.application.execution.pty_frames import PtyFrameFault
from jeff.application.execution.pty_session import PtyGrant, PtySession
from jeff.application.storage import StorageFault
from jeff.infrastructure.postgres_execution import find_authority, find_service_authority
from jeff.infrastructure.postgres_pty_authority import (
    pty_authority,
    record_control,
    record_launch_intent,
    record_native_control,
)
from jeff.infrastructure.postgres_storage import Connection, PostgresStorage
from jeff.infrastructure.runtime_execution.pty_admission import (
    OneShotPtyAdmission,
    PtyHandoffIssuer,
)
from jeff.infrastructure.runtime_execution.pty_guest_io import admit_guest_session


@pytest.mark.parametrize(
    "fault", [None, "claim_ack", "intent_ack", "expired", "job_changed", "stop_ack", "exit"]
)
def test_interactive_handoff_requires_the_first_acknowledged_commit(
    monkeypatch: pytest.MonkeyPatch,
    fault: str | None,
) -> None:
    db = _Database()
    owner, project = uuid4(), uuid4()
    pending = _pending()
    assert isinstance(pending.grant, PtyGrant)
    manifest = PtyManifest(
        kind="interactive_pty_v1",
        project_id=project,
        canonical_root=Path("/fixture"),
        session_id=pending.session_id,
        grant=pending.grant,
    )
    lose_commit = False

    def forbidden() -> Connection:
        raise AssertionError("No PostgreSQL connection")

    @contextmanager
    def transaction(deadline: float, *, write: bool) -> Iterator[_Database]:
        with db.transaction(deadline, write=write) as connection:
            yield connection
        if lose_commit:
            raise StorageFault("storage_outcome_unconfirmed")

    store = PostgresStorage(forbidden, RuntimeError, owner)
    monkeypatch.setattr(store, "_transaction", transaction)
    deadline = time.monotonic() + 5

    def operation(
        name: str,
        *,
        approval: UUID | None = None,
        action: PtyManifest | None = None,
        digest: str | None = None,
    ) -> PtyAuthorityOperation:
        return PtyAuthorityOperation.model_validate(
            dict(
                operation=name,
                request_id=uuid4(),
                project_id=project,
                canonical_root=manifest.canonical_root,
                owner_instance_id=owner,
                manifest=action,
                approval_id=approval,
                current_manifest_digest=digest,
            )
        )

    proposed = pty_authority(
        store, operation("propose", action=manifest, digest=manifest.digest), deadline=deadline
    )
    approval = proposed.record.approval_id
    assert proposed.launch_claim is None
    for finder in (find_authority, find_service_authority):
        with pytest.raises(ReviewFault, match="execution_not_found"):
            finder(cast(Connection, db), approval)
    with pytest.raises(ReviewFault, match="execution_target_mismatch"):
        pty_authority(
            store, operation("approve", approval=approval, digest="0" * 64), deadline=deadline
        )
    pty_authority(
        store, operation("approve", approval=approval, digest=manifest.digest), deadline=deadline
    )
    claim = operation("claim", approval=approval, digest=manifest.digest)
    if fault == "claim_ack":
        lose_commit = True
        with pytest.raises(StorageFault) as error:
            pty_authority(store, claim, deadline=deadline)
        assert error.value.code == "storage_outcome_unconfirmed"
        lose_commit = False
    else:
        fresh = pty_authority(store, claim, deadline=deadline)
        assert fresh.launch_claim is not None and "launch_claim" not in fresh.model_dump()
        with pytest.raises(ReviewFault, match="execution_conflict"):
            record_launch_intent(store, fresh.model_copy(), deadline=deadline)
        if fault == "expired":
            store._proposal_deadlines[approval] = 0
            with pytest.raises(ReviewFault, match="execution_expired"):
                record_launch_intent(store, fresh, deadline=deadline)
        elif fault == "job_changed":
            from jeff.infrastructure.postgres_execution import save_authority

            save_authority(
                cast(Connection, db), fresh.record.model_copy(update={"job_id": uuid4()})
            )
            with pytest.raises(ReviewFault, match="execution_conflict"):
                record_launch_intent(store, fresh, deadline=deadline)
        elif fault == "intent_ack":
            lose_commit = True
            with pytest.raises(StorageFault) as error:
                record_launch_intent(store, fresh, deadline=deadline)
            assert error.value.code == "storage_outcome_unconfirmed"
            lose_commit = False
        else:
            record_launch_intent(store, fresh, deadline=deadline)
        with pytest.raises(ReviewFault, match="execution_conflict"):
            record_launch_intent(store, fresh, deadline=deadline)
        issuer = PtyHandoffIssuer(fresh)
        challenge, key = "d" * 64, b"x" * 32
        message = issuer.issue(challenge, key=key)
        with pytest.raises(PtyFrameFault, match="already used"):
            issuer.issue(challenge, key=key)
        session = PtySession(
            session_id=manifest.session_id,
            owner_instance_id=owner,
            job_id=fresh.record.job_id,
            grant=manifest.grant,
        )
        for tampered, wrong_key in (
            (message, b"y" * 32),
            (
                message.model_copy(
                    update={"payload": message.payload.model_copy(update={"claim_id": uuid4()})}
                ),
                key,
            ),
        ):
            with pytest.raises(PtyFrameFault, match="authenticator"):
                OneShotPtyAdmission.authenticate(
                    issuer.review,
                    expected_claim_id=fresh.launch_claim,
                    guest_challenge=challenge,
                    message=tampered,
                    key=wrong_key,
                )
        verifier = OneShotPtyAdmission.authenticate(
            issuer.review,
            expected_claim_id=fresh.launch_claim,
            guest_challenge=challenge,
            message=message,
            key=key,
        )
        assert admit_guest_session(session, verifier, now_ms=100).stage == "active"
        with pytest.raises(PtyFrameFault, match="already consumed"):
            admit_guest_session(session, verifier, now_ms=100)
        if fault in (None, "stop_ack", "exit"):
            birth = PtyContainerBirth(
                engine_id="fixture-engine",
                container_id="a" * 64,
                created_at="2026-01-01T00:00:00Z",
            )
            with pytest.raises(ReviewFault, match="execution_conflict"):
                record_control(store, fresh, birth, "intent", deadline=deadline)
            record_control(store, fresh, birth, "created", deadline=deadline)
            foreign = birth.model_copy(update={"container_id": "b" * 64})
            with pytest.raises(ReviewFault, match="execution_conflict"):
                record_control(store, fresh, foreign, "intent", deadline=deadline)
            if fault == "exit":
                record_control(store, fresh, birth, "remove_intent", deadline=deadline, exit_code=0)
                with pytest.raises(ReviewFault, match="execution_conflict"):
                    record_control(store, fresh, birth, "exited", deadline=deadline, exit_code=1)
                record_control(store, fresh, birth, "exited", deadline=deadline, exit_code=0)
            elif fault == "stop_ack":
                lose_commit = True
                with pytest.raises(StorageFault):
                    record_control(store, fresh, birth, "intent", deadline=deadline)
                lose_commit = False
                for phase in ("intent", "cancelled"):
                    with pytest.raises(ReviewFault, match="execution_conflict"):
                        record_control(store, fresh, birth, phase, deadline=deadline)
            else:
                record_control(store, fresh, birth, "intent", deadline=deadline)
                record_control(store, fresh, birth, "cancelled", deadline=deadline)
                with pytest.raises(ReviewFault, match="execution_conflict"):
                    record_control(store, fresh, birth, "cancelled", deadline=deadline)
    replay = pty_authority(store, claim, deadline=deadline)
    assert replay.record.claim_state == ("finished" if fault in (None, "exit") else "claimed")
    assert replay.launch_claim is None
    assert replay.record.launch_intent_recorded is (
        True if fault in (None, "intent_ack", "stop_ack", "exit") else None
    )
    assert replay.record.exit_phase == ("exited" if fault == "exit" else None)
    assert replay.record.stop_phase == (
        "cancelled" if fault is None else "intent" if fault == "stop_ack" else None
    )
    with pytest.raises(ReviewFault, match="execution_conflict"):
        record_launch_intent(store, replay, deadline=deadline)
    with pytest.raises(PtyFrameFault, match="acknowledged fresh claim"):
        PtyHandoffIssuer(replay)
    assert not store._launch_claims


@pytest.mark.parametrize("cancel", [False, True])
def test_native_journal_commits_exact_child_without_docker_handoff(
    monkeypatch: pytest.MonkeyPatch,
    cancel: bool,
) -> None:
    db = _Database()
    owner = uuid4()
    manifest = _native_manifest().model_copy(update={"canonical_root": Path("/fixture")})
    store = PostgresStorage(lambda: pytest.fail("No PostgreSQL connection"), RuntimeError, owner)
    monkeypatch.setattr(store, "_transaction", db.transaction)
    deadline = time.monotonic() + 5

    def call(op: str, **fields: object) -> PtyAuthorityResult:
        return pty_authority(
            store,
            PtyAuthorityOperation.model_validate(
                dict(
                    operation=op,
                    request_id=uuid4(),
                    project_id=manifest.project_id,
                    canonical_root=manifest.canonical_root,
                    owner_instance_id=owner,
                    **fields,
                )
            ),
            deadline=deadline,
        )

    proposed = call("propose", manifest=manifest, current_manifest_digest=manifest.digest)
    approval = proposed.record.approval_id
    fields = {"approval_id": approval, "current_manifest_digest": manifest.digest}
    call("approve", **fields)
    fresh = call("claim", **fields)
    with pytest.raises(PtyFrameFault, match="Native authority"):
        PtyHandoffIssuer(fresh)
    record_launch_intent(store, fresh, deadline=deadline)
    record_native_control(store, fresh, 41, "started", deadline=deadline)
    with pytest.raises(ReviewFault):
        record_native_control(store, fresh, 42, "intent", deadline=deadline)
    if cancel:
        record_native_control(store, fresh, 41, "intent", deadline=deadline)
        record_native_control(store, fresh, 41, "cancelled", deadline=deadline)
    else:
        record_native_control(store, fresh, 41, "exited", deadline=deadline, exit_code=0)
    observed = call("show", approval_id=approval)
    assert observed.launch_claim is None and observed.record.claim_state == "finished"
    assert observed.record.native_pid == 41 and observed.record.container_birth is None
    assert observed.record.stop_phase == ("cancelled" if cancel else None)
    assert observed.record.exit_code == (None if cancel else 0)
