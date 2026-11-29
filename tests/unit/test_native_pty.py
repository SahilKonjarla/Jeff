"""Native review is separate from Docker and grants no launch by itself."""

import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from jeff.application.execution.native_pty import (
    NativePtyArtifact,
    NativePtyLaunchCall,
    NativePtyLaunchContext,
    NativePtyManifest,
    NativePtySettings,
)
from jeff.application.execution.pty_authority import (
    PtyAuthorityOperation,
    PtyAuthorityRecord,
    PtyAuthorityResult,
)
from jeff.application.execution.pty_session import PtyGrant
from jeff.domain.execution import AuthorityState, fingerprint
from jeff.infrastructure.runtime_execution.native_pty_launch import open_reviewed_native_pty
from jeff.infrastructure.runtime_pty_reservation import PtyLaunchRefused


def _manifest() -> NativePtyManifest:
    return NativePtyManifest(
        project_id=uuid4(),
        canonical_root=Path("/fixture"),
        session_id=uuid4(),
        launch_context=NativePtyLaunchContext.for_workspace(Path("/private-workspace")),
        artifact=NativePtyArtifact(
            executable_sha256="a" * 64,
            info_sha256="b" * 64,
            code_directory_hash="c" * 40,
        ),
    )


def test_review_binds_artifact_signing_identity_and_session() -> None:
    manifest = _manifest()
    assert NativePtyManifest.model_validate_json(manifest.model_dump_json()) == manifest
    for change in (
        {"artifact": manifest.artifact.model_dump() | {"code_directory_hash": "d" * 40}},
        {"artifact": manifest.artifact.model_dump() | {"executable_sha256": "e" * 64}},
        {"session_id": uuid4()},
        {
            "launch_context": NativePtyLaunchContext.for_workspace(
                Path("/different-workspace")
            ).model_dump()
        },
        {"rows": 40, "columns": 120},
    ):
        assert (
            NativePtyManifest.model_validate(manifest.model_dump() | change).digest
            != manifest.digest
        )


@pytest.mark.parametrize(
    "scope",
    [
        {"argv": ["/bin/sh"]},
        {"filesystem": "project"},
        {"network": "loopback"},
        {"lifetime_ms": 15001},
        {"input_budget": 256.0},
        {"input_budget": 512},
        {"resize_budget": 9},
        {"canonical_root": Path("relative")},
        {"kind": "interactive_pty_v1"},
    ],
)
def test_native_review_refuses_broader_grants(scope: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        NativePtyManifest.model_validate(_manifest().model_dump() | scope)


def test_review_serializes_only_the_complete_fixed_environment() -> None:
    manifest = _manifest()
    context = manifest.model_dump(mode="json")["launch_context"]
    assert context == {
        "working_directory": "/private-workspace",
        "classification": "development",
        "environment": [["HOME", "/private-workspace"], ["PATH", "/usr/bin:/bin"], ["LC_ALL", "C"]],
    }
    with pytest.raises(ValidationError, match="fixed native terminal environment"):
        NativePtyLaunchContext.model_validate(
            context | {"environment": [*context["environment"], ["EXTRA", "1"]]}
        )
    with pytest.raises(ValidationError, match="fixed native terminal environment"):
        NativePtyLaunchContext.model_validate(context | {"working_directory": "/other"})


def test_old_native_review_digest_is_readable_but_not_a_new_proposal() -> None:
    payload = _manifest().model_dump(mode="json", exclude={"launch_context"})
    old = NativePtyManifest.model_validate(payload)
    assert old.launch_context is None and old.digest == fingerprint(payload)
    with pytest.raises(ValidationError, match="bind their launch context"):
        PtyAuthorityOperation(
            operation="propose",
            request_id=uuid4(),
            project_id=old.project_id,
            canonical_root=old.canonical_root,
            owner_instance_id=uuid4(),
            manifest=old,
            current_manifest_digest=old.digest,
        )


@pytest.mark.parametrize("legacy", [False, True])
def test_preclaim_refuses_changed_or_unbound_workspace(legacy: bool) -> None:
    manifest = _manifest()
    if legacy:
        manifest = manifest.model_copy(update={"launch_context": None})
    owner = uuid4()
    record = PtyAuthorityRecord(
        proposal_id=uuid4(),
        approval_id=uuid4(),
        job_id=uuid4(),
        project_id=manifest.project_id,
        canonical_root=manifest.canonical_root,
        owner_instance_id=owner,
        manifest=manifest,
        manifest_digest=manifest.digest,
        state=AuthorityState.APPROVED,
        created_at_ms=1,
        expires_at_ms=2,
    )
    settings = NativePtySettings(
        bundle=Path("/fixture-bundle.app"),
        workspace=Path("/different-workspace"),
        artifact=manifest.artifact,
    )
    operations = []

    def review(operation: PtyAuthorityOperation, *, deadline: float) -> PtyAuthorityResult:
        operations.append(operation.operation)
        assert operation.operation == "show"
        return PtyAuthorityResult(record=record)

    call = NativePtyLaunchCall(
        kind="native_pty_fixture_v1",
        request_id=uuid4(),
        project_id=record.project_id,
        canonical_root=record.canonical_root,
        approval_id=record.approval_id,
        reviewed_digest=record.manifest_digest,
    )
    with pytest.raises(PtyLaunchRefused):
        open_reviewed_native_pty(
            settings,
            SimpleNamespace(pty_authority=review),
            owner,
            call,
            deadline=time.monotonic() + 2,
        )
    assert operations == ["show"]


def test_native_helper_is_not_a_valid_docker_pty_program() -> None:
    with pytest.raises(ValidationError):
        PtyGrant(job_manifest_digest="a" * 64, pty_backend_digest="b" * 64, argv=("jeff-pty",))
