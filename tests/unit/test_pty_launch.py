"""Interactive controller sequencing; no Docker process or real PostgreSQL writer."""

from collections.abc import Callable
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest
from test_guard_execution import guarded as _guarded_fixture
from test_pty_session import _pending

from jeff.application.execution.guard_execution import GuardedExecutionManifest
from jeff.application.execution.pty_authority import (
    PtyAuthorityOperation,
    PtyAuthorityRecord,
    PtyAuthorityResult,
    PtyManifest,
)
from jeff.application.execution.pty_session import PtyCancel, PtyGrant, PtyInput, PtyRequest
from jeff.domain.execution import AuthorityState
from jeff.infrastructure.runtime_execution import pty_launch as launch
from jeff.infrastructure.runtime_execution.pty_attach_io import InteractiveCapture
from jeff.infrastructure.runtime_execution.pty_bootstrap import _CHALLENGE, _HANDOFF
from jeff.infrastructure.runtime_execution.pty_launch import InteractiveLaunchBackend

guarded = _guarded_fixture


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "pin",
        "wrong_review",
        "job_digest",
        "job_argv",
        "job_scope",
        "job_timeout",
        "claim_ack",
        "replay",
        "intent_ack",
        "open",
        "attachment",
        "short_write",
        "stop_ack",
        "stop_unconfirmed",
        "stop_foreign",
    ],
)
def test_only_confirmed_claim_and_intent_open_interactive_capture(
    monkeypatch: pytest.MonkeyPatch,
    guarded: GuardedExecutionManifest,
    fault: str | None,
) -> None:
    pending = _pending()
    assert isinstance(pending.grant, PtyGrant)
    project = uuid4() if fault == "job_scope" else guarded.profile.project_id
    approval, claim = uuid4(), uuid4()
    root = guarded.profile.canonical_root
    payload = guarded.model_dump()
    if fault != "job_argv":
        payload["original"]["argv"] = pending.grant.argv
    job = GuardedExecutionManifest.model_validate(payload)
    grant = pending.grant.model_copy(
        update={
            "job_manifest_digest": "a" * 64 if fault == "job_digest" else job.fingerprint,
            "lifetime_ms": 6000 if fault == "job_timeout" else pending.grant.lifetime_ms,
        }
    )
    manifest = PtyManifest(
        kind="interactive_pty_v1",
        project_id=project,
        canonical_root=root,
        session_id=pending.session_id,
        grant=grant,
    )
    reviewed = PtyAuthorityRecord(
        proposal_id=uuid4(),
        approval_id=approval,
        job_id=pending.job_id,
        project_id=project,
        canonical_root=root,
        owner_instance_id=pending.owner_instance_id,
        manifest=manifest,
        manifest_digest=manifest.digest,
        state=AuthorityState.APPROVED,
        created_at_ms=1,
        expires_at_ms=10,
    )
    claimed = PtyAuthorityRecord.model_validate(
        reviewed.model_dump()
        | {
            "state": AuthorityState.CONSUMED,
            "claim_id": claim,
            "claim_state": "claimed",
            "claimed_at_ms": 2,
        }
    )
    trace: list[str] = []
    capture = SimpleNamespace(stdin=None, stdout=None, stderr=None)
    challenge = _CHALLENGE.pack(b"JPQ1", b"c" * 32)

    class Store:
        def pty_authority(
            self, operation: PtyAuthorityOperation, *, deadline: float
        ) -> PtyAuthorityResult:
            assert deadline == 0.2 and operation.approval_id == approval
            trace.append(operation.operation)
            if operation.operation == "show":
                return PtyAuthorityResult(record=reviewed)
            if fault == "claim_ack":
                raise OSError("synthetic commit acknowledgement loss")
            assert operation.current_manifest_digest == manifest.digest
            return PtyAuthorityResult(
                record=claimed, launch_claim=None if fault == "replay" else claim
            )

        def record_launch_intent(self, claim: PtyAuthorityResult, *, deadline: float) -> None:
            assert claim.launch_claim == claimed.claim_id and deadline == 0.2
            trace.append("intent")
            if fault == "intent_ack":
                raise OSError("synthetic intent acknowledgement loss")

    class Backend:
        def verify(
            self, action: PtyManifest, binding: GuardedExecutionManifest, *, deadline: float
        ) -> str:
            assert action == manifest and binding == job and deadline == 0.2
            trace.append("verify")
            return "a" * 64 if fault == "pin" else action.digest

        def capture_slot(self) -> InteractiveCapture:
            trace.append("slot")
            return capture

        def open_non_tty(
            self,
            observed: InteractiveCapture,
            result: PtyAuthorityResult,
            binding: GuardedExecutionManifest,
            *,
            deadline: float,
        ) -> None:
            assert (
                observed is capture
                and result.launch_claim == claim
                and binding == job
                and deadline == 0.2
            )
            trace.append("open")
            if fault == "open":
                raise OSError("synthetic open acknowledgement loss")

        def verify_attachment(
            self,
            observed: InteractiveCapture,
            record: PtyAuthorityRecord,
            binding: GuardedExecutionManifest,
            *,
            deadline: float,
        ) -> None:
            assert observed is capture and record == claimed and binding == job and deadline == 0.2
            trace.append("attachment")
            if fault == "attachment" or (fault == "stop_foreign" and "write" in trace):
                raise OSError("synthetic foreign attachment")

        def stop_owned(
            self,
            observed: InteractiveCapture,
            record: PtyAuthorityRecord,
            binding: GuardedExecutionManifest,
            *,
            deadline: float,
        ) -> bool:
            assert observed is capture and record == claimed and binding == job and deadline == 0.2
            trace.append("stop")
            if fault == "stop_ack":
                raise OSError("synthetic stop acknowledgement loss")
            return fault != "stop_unconfirmed"

    class BootstrapIO:
        def __init__(
            self,
            observed: InteractiveCapture,
            *,
            clock_ms: Callable[[], int],
            require_verified: Callable[[InteractiveCapture, int], None],
        ) -> None:
            assert observed is capture and clock_ms() == 100
            self._verify = require_verified

        def read(self, limit: int, *, deadline_ms: int) -> bytes:
            self._verify(capture, deadline_ms)
            trace.append("read")
            return challenge[:limit]

        def write(self, data: bytes, *, deadline_ms: int) -> int:
            self._verify(capture, deadline_ms)
            trace.append("write")
            assert len(data) == _HANDOFF.size and data.startswith(b"JPH1")
            return len(data) - int(fault == "short_write")

    monkeypatch.setattr(launch, "CapturedPtyBootstrapIO", BootstrapIO)
    worker = launch.PtyLaunchController(
        Store(),
        cast(InteractiveLaunchBackend, Backend()),
        pending.owner_instance_id,
        clock_ms=lambda: 100,
    )
    call = launch.PtyLaunchCall(
        request_id=uuid4(),
        project_id=project,
        canonical_root=root,
        approval_id=approval,
        reviewed_digest="f" * 64 if fault == "wrong_review" else manifest.digest,
        job_manifest=job,
    )
    result = worker.start(call, deadline_ms=200)
    expected = {
        "wrong_review": ["show"],
        "pin": ["show", "verify"],
        **dict.fromkeys(("job_digest", "job_argv", "job_scope", "job_timeout"), ["show"]),
        "claim_ack": ["show", "verify", "claim"],
        "replay": ["show", "verify", "claim"],
        "intent_ack": ["show", "verify", "claim", "intent"],
        "open": ["show", "verify", "claim", "intent", "slot", "open"],
        "attachment": ["show", "verify", "claim", "intent", "slot", "open", "attachment"],
    }.get(
        fault or "",
        [
            "show",
            "verify",
            "claim",
            "intent",
            "slot",
            "open",
            "attachment",
            "attachment",
            "read",
            "attachment",
            "write",
        ],
    )
    assert trace == expected
    assert result.outcome == (
        "bootstrap_sent"
        if fault is None or fault.startswith("stop_")
        else "refused"
        if fault
        in ("wrong_review", "pin", "replay", "job_digest", "job_argv", "job_scope", "job_timeout")
        else "unknown"
    )
    assert (worker._capture is capture) == ("slot" in trace)
    assert worker.start(call, deadline_ms=200).outcome == "refused" and trace == expected
    assert (
        worker.cancel(
            PtyRequest(session_id=uuid4(), sequence=1, action=PtyCancel()), deadline_ms=200
        ).outcome
        == "unknown"
    )
    assert (
        worker.cancel(
            PtyRequest(
                session_id=manifest.session_id, sequence=1, action=PtyInput(data=b"hello\n")
            ),
            deadline_ms=200,
        ).outcome
        == "unknown"
    )
    assert trace == expected
    cancel = PtyRequest(session_id=manifest.session_id, sequence=1, action=PtyCancel())
    assert worker.cancel(cancel, deadline_ms=200).outcome == (
        "cancelled" if fault is None else "unknown"
    )
    assert worker.cancel(cancel, deadline_ms=200).outcome == "unknown"
    tail = ["attachment"] if fault == "stop_foreign" else ["attachment", "stop"]
    assert trace == expected + (tail if result.outcome == "bootstrap_sent" else [])
