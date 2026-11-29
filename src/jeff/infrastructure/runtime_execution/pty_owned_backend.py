"""Private PTY ownership orchestration; no discovery or reconstruction from SQL."""

import math
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from threading import get_ident
from typing import BinaryIO, Literal, Protocol, cast
from uuid import uuid4

from jeff.application.execution import DockerBackendFault, DockerLifecycleBackend
from jeff.application.execution.guard_execution import GuardedExecutionManifest
from jeff.application.execution.pty_authority import (
    PtyAuthorityRecord,
    PtyAuthorityResult,
    PtyContainerBirth,
    PtyManifest,
)
from jeff.application.execution.pty_terminal import TerminalEnd

from .cleanup import _stop_remove_exact_pty
from .guard_artifacts import pty_artifact_paths
from .policy import _mapping, inspect_exact_owned
from .pty_attach_io import InteractiveCapture


class PtyControlJournal(Protocol):
    def record_pty_control(
        self,
        claim: PtyAuthorityResult,
        birth: PtyContainerBirth,
        phase: Literal["created", "intent", "cancelled", "remove_intent", "exited"],
        *,
        deadline: float,
        exit_code: int | None = None,
    ) -> None: ...


@dataclass(eq=False)
class _Capture:
    stdin: BinaryIO | None = None
    stdout: BinaryIO | None = None
    stderr: BinaryIO | None = None
    observed_id: str | None = None
    birth: PtyContainerBirth | None = None
    claim: PtyAuthorityResult | None = None
    job: GuardedExecutionManifest | None = None
    nonce: str = ""
    stop_spent: bool = False
    # Native fault fixtures replace Popen before importing the daemon runtime.
    process: "subprocess.Popen[bytes] | None" = None

    def retain_process(self, process: "subprocess.Popen[bytes]") -> None:
        if self.process is not None:
            raise DockerBackendFault("docker_ownership_unconfirmed")
        self.process = process
        self.stdin = cast(BinaryIO | None, process.stdin)
        self.stdout = cast(BinaryIO | None, process.stdout)
        self.stderr = cast(BinaryIO | None, process.stderr)


class VerifiedPtyTransport(Protocol):
    """Installation-owned guest preparation and original non-TTY Docker operations."""

    def verify(
        self, manifest: PtyManifest, job: GuardedExecutionManifest, *, deadline: float
    ) -> str: ...

    def check_target(self, job: GuardedExecutionManifest, *, deadline: float) -> None:
        """Recheck the pinned binary, original socket and engine, or refuse."""
        ...

    def create(
        self,
        claim: PtyAuthorityResult,
        job: GuardedExecutionManifest,
        labels: dict[str, str],
        *,
        artifacts: tuple[Path, ...],
        deadline: float,
    ) -> str:
        """Mount the verified artifacts read-only; return the full original Create ID."""
        ...

    def check_config(
        self,
        raw: dict[str, object],
        claim: PtyAuthorityResult,
        job: GuardedExecutionManifest,
        *,
        deadline: float,
    ) -> None:
        """Check image, mounts, guest, bounds and non-TTY config against reviewed facts."""
        ...

    def attach(self, capture: _Capture, *, deadline: float) -> None:
        """Retain original process/pipe objects in the capture before checking the result."""
        ...


class PtyOwnedBackend:
    """One private launch slot. Only the original worker can act on its capture."""

    def __init__(
        self,
        transport: VerifiedPtyTransport,
        docker: DockerLifecycleBackend,
        journal: PtyControlJournal,
    ) -> None:
        self._transport, self._docker, self._journal = transport, docker, journal
        self._worker = get_ident()
        self._slot: _Capture | None = None
        self._opened = False

    def _check(self, deadline: float) -> None:
        if (
            get_ident() != self._worker
            or not math.isfinite(deadline)
            or time.monotonic() >= deadline
        ):
            raise DockerBackendFault("docker_ownership_unconfirmed")

    def verify(
        self, manifest: PtyManifest, job: GuardedExecutionManifest, *, deadline: float
    ) -> str:
        self._check(deadline)
        pty_artifact_paths(
            job.profile.platform, manifest.grant.pty_backend_digest, deadline=deadline
        )
        return self._transport.verify(manifest, job, deadline=deadline)

    def capture_slot(self) -> _Capture:
        if get_ident() != self._worker or self._slot is not None:
            raise DockerBackendFault("docker_ownership_unconfirmed")
        self._slot = _Capture(nonce=uuid4().hex)
        return self._slot

    @staticmethod
    def _labels(capture: _Capture, record: PtyAuthorityRecord) -> dict[str, str]:
        return {
            "jeff.job": str(record.job_id),
            "jeff.claim": str(record.claim_id),
            "jeff.nonce": capture.nonce,
        }

    def _engine(self, job: GuardedExecutionManifest, deadline: float) -> None:
        self._check(deadline)
        self._transport.check_target(job, deadline=deadline)
        self._check(deadline)

    def _inspect(
        self,
        slot: _Capture,
        record: PtyAuthorityRecord,
        job: GuardedExecutionManifest,
        deadline: float,
    ) -> dict[str, object]:
        identifier = slot.observed_id
        if identifier is None:
            raise DockerBackendFault("docker_ownership_unconfirmed")
        return inspect_exact_owned(
            identifier,
            slot.birth.created_at if slot.birth else None,
            self._labels(slot, record),
            check_engine=lambda: self._engine(job, deadline),
            inspect=lambda: self._docker.inspect(
                job.profile.endpoint, identifier, deadline=deadline
            ),
        )

    def open_non_tty(
        self,
        capture: InteractiveCapture,
        claim: PtyAuthorityResult,
        job: GuardedExecutionManifest,
        *,
        deadline: float,
    ) -> None:
        self._check(deadline)
        slot = self._slot
        record = claim.record
        if (
            slot is None
            or slot is not capture
            or self._opened
            or claim.launch_claim is None
            or not isinstance(record.manifest, PtyManifest)
            or job.fingerprint != record.manifest.grant.job_manifest_digest
            or job.argv != record.manifest.grant.argv
            or (job.profile.project_id, job.profile.canonical_root)
            != (record.project_id, record.canonical_root)
        ):
            raise DockerBackendFault("docker_authority_required")
        self._opened = True  # Even an ambiguous Create result is not replayable.
        slot.claim, slot.job = claim, job
        self._engine(job, deadline)
        artifacts = pty_artifact_paths(
            job.profile.platform,
            record.manifest.grant.pty_backend_digest,
            deadline=deadline,
        )
        try:
            identifier = self._transport.create(
                claim,
                job,
                self._labels(slot, record),
                artifacts=artifacts,
                deadline=deadline,
            )
        except DockerBackendFault as error:
            slot.observed_id = error.observed_container_id  # Evidence only, never ownership.
            raise
        if re.fullmatch(r"[0-9a-f]{64}", identifier) is None:
            raise DockerBackendFault("docker_ownership_unconfirmed")
        slot.observed_id = identifier
        raw = self._inspect(slot, record, job, deadline)
        self._transport.check_config(raw, claim, job, deadline=deadline)
        state = _mapping(raw.get("State"))
        if state.get("Status") != "created" or state.get("Running") is not False:
            raise DockerBackendFault("docker_ownership_unconfirmed")
        created_at = raw.get("Created")
        if not isinstance(created_at, str):
            raise DockerBackendFault("docker_ownership_unconfirmed")
        birth = PtyContainerBirth(
            engine_id=job.profile.engine_id,
            container_id=identifier,
            created_at=created_at,
        )
        self._journal.record_pty_control(claim, birth, "created", deadline=deadline)
        slot.birth = birth
        raw = self._inspect(slot, record, job, deadline)
        self._transport.check_config(raw, claim, job, deadline=deadline)
        state = _mapping(raw.get("State"))
        if state.get("Status") != "created" or state.get("Running") is not False:
            raise DockerBackendFault("docker_ownership_unconfirmed")
        self._engine(job, deadline)
        self._transport.attach(slot, deadline=deadline)

    def verify_attachment(
        self,
        capture: InteractiveCapture,
        record: PtyAuthorityRecord,
        job: GuardedExecutionManifest,
        *,
        deadline: float,
    ) -> None:
        slot = self._slot
        if (
            slot is None
            or slot is not capture
            or slot.claim is None
            or slot.claim.record != record
            or slot.job != job
            or slot.birth is None
            or slot.observed_id != slot.birth.container_id
            or any(pipe is None for pipe in (slot.stdin, slot.stdout, slot.stderr))
        ):
            raise DockerBackendFault("docker_ownership_unconfirmed")
        raw = self._inspect(slot, record, job, deadline)
        self._transport.check_config(raw, slot.claim, job, deadline=deadline)

    def finish_owned(
        self,
        capture: InteractiveCapture,
        record: PtyAuthorityRecord,
        job: GuardedExecutionManifest,
        code: int,
        *,
        deadline: float,
    ) -> TerminalEnd:
        """Confirm original attachment and engine exit before a one-shot exact removal."""
        slot = self._slot
        unknown = TerminalEnd("unknown")
        self._check(deadline)
        if (
            slot is None
            or slot is not capture
            or slot.stop_spent
            or slot.claim is None
            or slot.birth is None
            or slot.process is None
            or type(code) is not int
            or not 0 <= code <= 255
        ):
            return unknown
        slot.stop_spent = True  # Cancel and normal completion cannot both mutate the container.
        claim, birth = slot.claim, slot.birth
        endpoint, identifier = job.profile.endpoint, birth.container_id
        try:
            self.verify_attachment(slot, record, job, deadline=deadline)
            if slot.process.wait(timeout=max(0, deadline - time.monotonic())) != code:
                return unknown

            def exited() -> bool:
                state = _mapping(self._inspect(slot, record, job, deadline).get("State"))
                observed = state.get("ExitCode")
                return (
                    state.get("Status") == "exited"
                    and state.get("Running") is False
                    and state.get("Pid") == 0
                    and type(observed) is int
                    and observed == code
                )

            if not exited():
                return unknown
            self._journal.record_pty_control(
                claim, birth, "remove_intent", deadline=deadline, exit_code=code
            )
            if not exited():
                return unknown
            self._docker.remove(endpoint, identifier, deadline=deadline)
            self._engine(job, deadline)
            if not self._docker.absent(endpoint, identifier, deadline=deadline):
                return unknown
            self._engine(job, deadline)
            self._journal.record_pty_control(
                claim, birth, "exited", deadline=deadline, exit_code=code
            )
            return TerminalEnd("exited", code)
        except Exception:
            return unknown

    def stop_owned(
        self,
        capture: InteractiveCapture,
        record: PtyAuthorityRecord,
        job: GuardedExecutionManifest,
        *,
        deadline: float,
    ) -> bool:
        self._check(deadline)
        slot = self._slot
        if (
            slot is None
            or slot is not capture
            or slot.stop_spent
            or slot.claim is None
            or slot.birth is None
        ):
            return False
        slot.stop_spent = True
        self.verify_attachment(slot, record, job, deadline=deadline)
        claim, birth = slot.claim, slot.birth
        return _stop_remove_exact_pty(
            self._docker,
            endpoint=job.profile.endpoint,
            container_id=birth.container_id,
            deadline=deadline,
            inspect_owned=lambda: self._inspect(slot, record, job, deadline),
            check_engine=lambda: self._engine(job, deadline),
            record_stop_intent=lambda: self._journal.record_pty_control(
                claim, birth, "intent", deadline=deadline
            ),
            record_cancelled=lambda: self._journal.record_pty_control(
                claim, birth, "cancelled", deadline=deadline
            ),
        )
