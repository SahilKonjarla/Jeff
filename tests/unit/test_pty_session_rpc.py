"""The private exchange accepts only bounded, session-scoped typed operations."""

import time
from collections import deque
from pathlib import Path
from typing import Never, TypedDict
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from test_pty_session import _pending

from jeff.application.execution.pty_authority import PtyAuthorityOperation
from jeff.application.execution.pty_session import PtyCancel, PtyInput, PtyRequest
from jeff.application.execution.pty_terminal import TerminalEnd, TerminalOutput
from jeff.infrastructure.runtime_execution.pty_worker_session import PtyWorkerSession
from jeff.infrastructure.runtime_ipc import decode_message
from jeff.infrastructure.runtime_ipc.pty_session import (
    PtyReviewRequest,
    PtySessionReply,
    PtySessionRequest,
    RpcTerminalAttachment,
    exchange_on_worker,
)
from jeff.infrastructure.runtime_ipc.requests import RpcRequest


class _ReviewScope(TypedDict):
    request_id: UUID
    project_id: UUID
    canonical_root: Path
    owner_instance_id: UUID
    approval_id: UUID


@pytest.mark.parametrize("action", [PtyCancel(), PtyInput(data=b"hello\n")])
def test_wire_roundtrip_keeps_pty_action_typed(action: PtyCancel | PtyInput) -> None:
    session = uuid4()
    request = PtySessionRequest(
        operation="submit",
        expected_instance_id=uuid4(),
        job_id=uuid4(),
        session_id=session,
        remaining_ms=1000,
        request=PtyRequest(session_id=session, sequence=1, action=action),
    )
    assert decode_message(request.model_dump_json().encode(), RpcRequest).root == request
    with pytest.raises(ValidationError):
        PtySessionRequest.model_validate(request.model_dump() | {"session_id": uuid4()})
    with pytest.raises(ValidationError):
        PtySessionRequest.model_validate(request.model_dump() | {"remaining_ms": 5001})


def test_review_wire_cannot_consume_a_claim_or_target_another_owner() -> None:
    owner = uuid4()
    scope = _ReviewScope(
        request_id=uuid4(),
        project_id=uuid4(),
        canonical_root=Path("/fixture"),
        owner_instance_id=owner,
        approval_id=uuid4(),
    )
    approve = PtyAuthorityOperation(operation="approve", current_manifest_digest="a" * 64, **scope)
    wire = PtyReviewRequest(expected_instance_id=owner, call=approve)
    assert RpcRequest.model_validate_json(wire.model_dump_json()).root == wire
    claim = PtyAuthorityOperation(operation="claim", current_manifest_digest="a" * 64, **scope)
    for operation, instance in ((claim, owner), (approve, uuid4())):
        with pytest.raises(ValidationError):
            PtyReviewRequest(expected_instance_id=instance, call=operation)


def test_output_and_exit_cannot_be_confused() -> None:
    assert PtySessionReply(outcome="exited", exit_code=0).exit_code == 0
    with pytest.raises(ValidationError):
        PtySessionReply(outcome="unknown", exit_code=0)
    with pytest.raises(ValidationError):
        PtySessionReply(outcome="output", text="\x1b[2J")


def test_client_to_original_worker_dispatch_rejects_wrong_job_and_does_not_replay() -> None:
    def clock() -> int:
        return time.monotonic_ns() // 1000000

    pending = _pending()
    session = pending.admit(
        pending.grant.digest, owner=pending.owner_instance_id, job=pending.job_id, now_ms=clock()
    )
    events = deque([TerminalOutput("pty fixture ready\n")])
    cancellations: list[PtyRequest] = []

    class Lane:
        def receive(self, *, deadline_ms: int) -> TerminalOutput:
            return events.popleft()

        def send_frame(self, frame: bytes, *, deadline_ms: int) -> Never:
            pytest.fail("This session must not send input or resize frames.")

        def cancel(self, request: PtyRequest, *, deadline_ms: int) -> TerminalEnd:
            cancellations.append(request)
            return TerminalEnd("cancelled")

    deadline = clock() + 500
    worker = PtyWorkerSession.open(session, Lane(), clock_ms=clock, deadline_ms=deadline)

    def exchange(request: PtySessionRequest, *, deadline: float) -> PtySessionReply:
        wire = decode_message(request.model_dump_json().encode(), RpcRequest).root
        assert isinstance(wire, PtySessionRequest)
        return exchange_on_worker(worker, wire, deadline=deadline)

    with pytest.raises(ValueError, match="not available"):
        RpcTerminalAttachment(
            exchange, session.owner_instance_id, uuid4(), session.session_id, deadline_ms=deadline
        )
    attachment = RpcTerminalAttachment(
        exchange,
        session.owner_instance_id,
        session.job_id,
        session.session_id,
        deadline_ms=deadline,
    )
    assert attachment.receive(deadline_ms=deadline) == TerminalOutput("pty fixture ready\n")
    cancel = PtyRequest(session_id=session.session_id, sequence=1, action=PtyCancel())
    assert attachment.submit(cancel, deadline_ms=deadline) == "accepted"
    assert attachment.receive(deadline_ms=deadline) == TerminalEnd("cancelled")
    assert attachment.submit(cancel, deadline_ms=deadline) == "unknown"
    assert cancellations == [cancel]
