"""An interactive handoff binds fresh-claim facts exactly once, without a runtime."""

from uuid import uuid4

import pytest
from pydantic import ValidationError
from test_pty_session import _pending

from jeff.application.execution.pty_frames import PtyFrameFault
from jeff.application.execution.pty_session import PtyGrant
from jeff.infrastructure.runtime_execution.pty_admission import (
    OneShotPtyAdmission,
    PtyApprovalEnvelope,
    PtyClaimHandoff,
)
from jeff.infrastructure.runtime_execution.pty_guest_io import admit_guest_session


@pytest.mark.parametrize("fault", [None, "claim", "challenge", "review", "session", "grant"])
def test_interactive_claim_handoff_is_exact_and_single_use(fault: str | None) -> None:
    pending = _pending()
    assert isinstance(pending.grant, PtyGrant)
    review = PtyApprovalEnvelope(
        action="interactive_pty_v1",
        approval_id=uuid4(),
        owner_id=pending.owner_instance_id,
        job_id=pending.job_id,
        session_id=pending.session_id,
        grant=pending.grant,
    )
    claim = uuid4()
    challenge = "d" * 64
    handoff = PtyClaimHandoff(
        kind="interactive_claim_v1",
        approval_digest="c" * 64 if fault == "review" else review.digest,
        claim_id=uuid4() if fault == "claim" else claim,
        guest_challenge="e" * 64 if fault == "challenge" else challenge,
    )
    verifier = OneShotPtyAdmission(
        review,
        expected_claim_id=claim,
        guest_challenge=challenge,
        authenticated_handoff=handoff,
    )
    if fault is None:
        assert admit_guest_session(pending, verifier, now_ms=100).stage == "active"
    else:
        candidate = pending
        if fault == "session":
            candidate = pending.model_copy(update={"session_id": uuid4()})
        if fault == "grant":
            candidate = pending.model_copy(
                update={
                    "grant": pending.grant.model_copy(update={"input_budget": 8}),
                }
            )
        with pytest.raises(PtyFrameFault, match="does not match"):
            admit_guest_session(candidate, verifier, now_ms=100)
    with pytest.raises(PtyFrameFault, match="already consumed"):
        admit_guest_session(pending, verifier, now_ms=100)


def test_ordinary_job_shaped_facts_cannot_be_parsed_as_interactive_authority() -> None:
    pending = _pending()
    payload = {
        "approval_id": uuid4(),
        "owner_id": pending.owner_instance_id,
        "job_id": pending.job_id,
        "session_id": pending.session_id,
        "grant": pending.grant,
    }
    with pytest.raises(ValidationError):
        PtyApprovalEnvelope.model_validate(payload)
    with pytest.raises(ValidationError):
        PtyApprovalEnvelope.model_validate(payload | {"action": "guarded_execution_v1"})
    with pytest.raises(ValidationError):
        PtyClaimHandoff.model_validate({"claim_id": uuid4(), "approval_digest": "f" * 64})
