"""One-shot interactive handoff facts; no claim store, wire, or launch wiring."""

import hmac
import os
import stat
import time
from pathlib import Path
from threading import get_ident
from typing import Literal
from uuid import UUID

from pydantic import ValidationError

from jeff.application.execution._model import _Model
from jeff.application.execution.pty_authority import PtyAuthorityResult, PtyManifest
from jeff.application.execution.pty_frames import PtyFrameFault
from jeff.application.execution.pty_session import Digest, PtyGrant, PtySession
from jeff.domain.execution import canonical_bytes, fingerprint
from jeff.infrastructure.docker_cli.transport import _safe_ancestors

from .pty_guest_io import VerifiedPtyAdmission


class PtyApprovalEnvelope(_Model):
    """Distinct reviewed scope; an ordinary command approval is not a PTY approval."""

    action: Literal["interactive_pty_v1"]
    approval_id: UUID
    owner_id: UUID
    job_id: UUID
    session_id: UUID
    grant: PtyGrant

    @property
    def digest(self) -> str:
        return fingerprint(self.model_dump(mode="json"))


class PtyClaimHandoff(_Model):
    """Private, authenticated-controller payload for an existing fresh claim."""

    kind: Literal["interactive_claim_v1"]
    approval_digest: Digest
    claim_id: UUID
    guest_challenge: Digest


class AuthenticatedPtyHandoff(_Model):
    payload: PtyClaimHandoff
    authenticator: Digest


def _authenticate(payload: PtyClaimHandoff, key: bytes) -> str:
    if type(key) is not bytes or len(key) != 32:
        raise PtyFrameFault("Expected a private per-launch authentication key.")
    data = b"jeff.interactive-claim.v1\0" + canonical_bytes(payload.model_dump(mode="json"))
    return hmac.digest(key, data, "sha256").hex()


class PtyHandoffIssuer:
    """Own the fresh commit acknowledgement, never an inspected historical record."""

    def __init__(self, claim: PtyAuthorityResult) -> None:
        if not isinstance(claim, PtyAuthorityResult) or claim.launch_claim is None:
            raise PtyFrameFault("Interactive handoff requires an acknowledged fresh claim.")
        checked = PtyAuthorityResult.model_validate(
            {
                "record": claim.record.model_dump(),
                "launch_claim": claim.launch_claim,
            }
        )
        record = checked.record
        if not isinstance(record.manifest, PtyManifest):
            raise PtyFrameFault("Native authority cannot authorize a Docker guest handoff.")
        self.review = PtyApprovalEnvelope(
            action="interactive_pty_v1",
            approval_id=record.approval_id,
            owner_id=record.owner_instance_id,
            job_id=record.job_id,
            session_id=record.manifest.session_id,
            grant=record.manifest.grant,
        )
        self._claim_id = checked.launch_claim
        self._worker = get_ident()

    def issue(self, guest_challenge: str, *, key: bytes) -> AuthenticatedPtyHandoff:
        if get_ident() != self._worker:
            raise PtyFrameFault("Interactive issuance requires the original controller.")
        claim_id, self._claim_id = self._claim_id, None
        if claim_id is None:
            raise PtyFrameFault("Interactive claim was already used for issuance.")
        payload = PtyClaimHandoff(
            kind="interactive_claim_v1",
            approval_digest=self.review.digest,
            claim_id=claim_id,
            guest_challenge=guest_challenge,
        )
        return AuthenticatedPtyHandoff(payload=payload, authenticator=_authenticate(payload, key))


def stage_pty_review(directory: Path, claim: PtyAuthorityResult, *, deadline: float) -> Path:
    """Create the guest's bounded review file once inside a private worker directory."""
    issuer = PtyHandoffIssuer(claim)
    payload = canonical_bytes(
        {
            "approval": issuer.review.model_dump(mode="json"),
            "claim_id": str(claim.launch_claim),
        }
    )
    if len(payload) > 8192 or time.monotonic() >= deadline:
        raise PtyFrameFault("Interactive review staging refused.")
    name = "pty_review.json"
    try:
        _safe_ancestors(directory, deadline=deadline)
        parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            info = os.fstat(parent)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise PtyFrameFault("Interactive review staging refused.")
            fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=parent,
            )
            try:
                if os.write(fd, payload) != len(payload):
                    raise PtyFrameFault("Interactive review staging unconfirmed.")
                os.fchmod(fd, 0o444)  # The non-root guest reads the single bind mount only.
                os.fsync(fd)
                written, named = os.fstat(fd), os.stat(directory / name, follow_symlinks=False)
                if not os.path.samestat(written, named) or time.monotonic() >= deadline:
                    raise PtyFrameFault("Interactive review staging unconfirmed.")
            finally:
                os.close(fd)
        finally:
            os.close(parent)
    except OSError:
        raise PtyFrameFault("Interactive review staging unconfirmed; do not replay.") from None
    return directory / name


class OneShotPtyAdmission:
    """Accept one exact handoff, even if its first attempted use fails.

    Both the expected claim and the received handoff must come from trusted
    wiring. This is a binding check, not a claim mint or an authenticator; a
    typed object or its digest is not evidence of a committed claim.
    """

    def __init__(
        self,
        reviewed: PtyApprovalEnvelope,
        *,
        expected_claim_id: UUID,
        guest_challenge: str,
        authenticated_handoff: PtyClaimHandoff,
    ) -> None:
        self._reviewed = PtyApprovalEnvelope.model_validate(reviewed.model_dump())
        self._expected = PtyClaimHandoff(
            kind="interactive_claim_v1",
            approval_digest=self._reviewed.digest,
            claim_id=expected_claim_id,
            guest_challenge=guest_challenge,
        )
        try:
            if not isinstance(authenticated_handoff, PtyClaimHandoff):
                raise ValueError
            self._handoff: PtyClaimHandoff | None = PtyClaimHandoff.model_validate(
                authenticated_handoff.model_dump()
            )
        except ValueError:
            raise PtyFrameFault("Expected a private interactive claim handoff.") from None
        self._worker = get_ident()

    @classmethod
    def authenticate(
        cls,
        reviewed: PtyApprovalEnvelope,
        *,
        expected_claim_id: UUID,
        guest_challenge: str,
        message: AuthenticatedPtyHandoff,
        key: bytes,
    ) -> "OneShotPtyAdmission":
        """Verify the private channel payload; key exchange and expiry remain external."""
        try:
            checked = AuthenticatedPtyHandoff.model_validate(message.model_dump())
        except ValidationError:
            raise PtyFrameFault("Invalid interactive claim authenticator.") from None
        if not hmac.compare_digest(checked.authenticator, _authenticate(checked.payload, key)):
            raise PtyFrameFault("Invalid interactive claim authenticator.")
        return cls(
            reviewed,
            expected_claim_id=expected_claim_id,
            guest_challenge=guest_challenge,
            authenticated_handoff=checked.payload,
        )

    def consume_live_admission(self, session: PtySession) -> VerifiedPtyAdmission:
        if get_ident() != self._worker:
            raise PtyFrameFault("Interactive handoff requires the original guest worker.")
        handoff, self._handoff = self._handoff, None
        if handoff is None:
            raise PtyFrameFault("Interactive claim handoff was already consumed.")
        try:
            pending = PtySession.model_validate(session.model_dump())
        except ValidationError:
            raise PtyFrameFault("Interactive session facts are invalid.") from None
        review = self._reviewed
        if (
            handoff != self._expected
            or pending.stage != "pending"
            or (pending.owner_instance_id, pending.job_id, pending.session_id)
            != (review.owner_id, review.job_id, review.session_id)
            or pending.grant != review.grant
        ):
            raise PtyFrameFault("Interactive claim handoff does not match the reviewed session.")
        return VerifiedPtyAdmission(
            owner_id=review.owner_id,
            job_id=review.job_id,
            session_id=review.session_id,
            grant_digest=review.grant.digest,
            job_manifest_digest=review.grant.job_manifest_digest,
            backend_digest=review.grant.pty_backend_digest,
        )
