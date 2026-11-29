"""Cold explicit execution composition and unchanged owned activation scope."""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from jeff.application.execution import (
    DockerCLIIdentity,
    DockerTargetDeclaration,
    GuardedDockerBackendConfiguration,
    GuardExecutionPolicy,
)
from jeff.application.execution.log_tail import LiveLogTail
from jeff.application.execution.ports import DockerOutputCapture
from jeff.application.execution_coordinator import ExecutionCoordinator
from jeff.application.projects import Failure, ProjectService
from jeff.infrastructure.runtime_output import GuardedOutputCollector, PytestOutputCollector
from jeff.infrastructure.runtime_state import Ownership
from jeff.infrastructure.runtime_storage import SQLiteStorage

from .. import runtime as _runtime

if TYPE_CHECKING:
    from jeff.infrastructure.postgres_execution_actor import PostgresExecutionActor
    from jeff.infrastructure.runtime_dispatch import RuntimeDispatcher
    from jeff.infrastructure.runtime_execution.pty_launch import PtyLaunchCall
    from jeff.infrastructure.runtime_pty_reservation import PtyReservation


def _attach_log_tail(capture: DockerOutputCapture, tail: LiveLogTail) -> None:
    if not isinstance(capture, GuardedOutputCollector):
        raise _runtime.DockerBackendFault("docker_output_failed")
    capture.follow_into(tail)


def create_internal_execution(
    *,
    owner: Ownership,
    storage: SQLiteStorage | PostgresExecutionActor,
    projects: ProjectService,
    instance_id: UUID,
    binary: Path,
    config: Path,
    metadata_home: Path,
    lifecycle_home: Path,
    declarations: tuple[DockerTargetDeclaration, ...],
    expected_binary: DockerCLIIdentity | None = None,
    deadline: float | None = None,
    guard_policy: GuardExecutionPolicy | None = None,
    require_guard: bool = False,
) -> ExecutionCoordinator:
    """Construct adapters without Docker queries, implicit discovery or new workers.

    Trusted startup or an internal caller supplies owned SQL and private fresh HOME paths.
    Construction validates those explicit resources but never queries/launches Docker,
    creates directories, loads default user state or starts another worker.
    """
    owner.check()
    if (
        storage.owner is not owner
        or storage.instance_id != instance_id
        or storage.snapshot().state != "ready"
    ):
        raise _runtime.DockerBackendFault("docker_authority_required")
    if (
        metadata_home == lifecycle_home
        or metadata_home in lifecycle_home.parents
        or lifecycle_home in metadata_home.parents
    ):
        raise _runtime.DockerBackendFault("docker_unsafe_configuration")
    inputs = _runtime.FilePreparedInputStore(owner)
    verifier = _runtime.DockerTargetInspector(binary, config, home=metadata_home, deadline=deadline)
    backend = _runtime.DockerLifecycleCLI(binary, config, lifecycle_home, deadline=deadline)
    if expected_binary is not None and (
        verifier.identity != expected_binary or backend.identity != expected_binary
    ):
        raise _runtime.DockerBackendFault("docker_unsafe_configuration")
    from jeff.infrastructure.runtime_execution.guard_artifacts import InstalledGuardVerifier

    guards = InstalledGuardVerifier(guard_policy) if guard_policy is not None else None
    controller = _runtime.DockerJobController(
        verifier, backend, inputs, storage, owner_instance_id=instance_id, guards=guards
    )
    return _runtime.ExecutionCoordinator(
        projects,
        storage,
        storage,
        inputs,
        inputs,
        verifier,
        controller,
        storage,
        _runtime.GuardedOutputCollector,
        profiles=lambda: storage.execution_profiles,
        declarations=declarations,
        instance_id=instance_id,
        proposal_lookup=storage,
        inspection=storage,
        listing=storage,
        stop_store=storage,
        guards=guards,
        require_guard=require_guard,
        attach_log_tail=_attach_log_tail,
        watch_store=storage,
        pytest_capture=lambda limit, token, paths: PytestOutputCollector(
            limit, run_token=token, approved_paths=paths
        ),
    )


def reserve_reviewed_pty(
    *,
    dispatcher: RuntimeDispatcher,
    owner: Ownership,
    storage: PostgresExecutionActor,
    call: PtyLaunchCall,
    execution: ExecutionCoordinator,
    deadline: float,
) -> PtyReservation:
    """Private composition for one already-reviewed PTY; no approval or public CLI here."""
    from jeff.infrastructure.runtime_execution.guard_artifacts import InstalledGuardVerifier
    from jeff.infrastructure.runtime_execution.pty_docker import PtyDockerTransport
    from jeff.infrastructure.runtime_execution.pty_launch import (
        LaunchedPtyLifetime,
        PtyLaunchController,
    )
    from jeff.infrastructure.runtime_execution.pty_owned_backend import PtyOwnedBackend
    from jeff.infrastructure.runtime_pty_reservation import PtyLaunchRefused

    owner.check()
    configuration = storage.execution_backend
    verifier, controller = execution.verifier, execution.controller
    if (
        storage.owner is not owner
        or storage.snapshot().state != "ready"
        or configuration is None
        or execution.instance_id != storage.instance_id
        or not isinstance(verifier, _runtime.DockerTargetInspector)
        or not isinstance(controller, _runtime.DockerJobController)
        or not isinstance(controller.backend, _runtime.DockerLifecycleCLI)
    ):
        raise _runtime.DockerBackendFault("docker_authority_required")
    cli = controller.backend
    declarations = tuple(
        item for item in configuration.declarations if item.profile == call.job_manifest.profile
    )
    if len(declarations) != 1:
        raise _runtime.DockerBackendFault("docker_target_mismatch")

    def open_session(end: float) -> LaunchedPtyLifetime:
        try:
            owner.check()
            InstalledGuardVerifier(configuration.guard).check(call.job_manifest, deadline=end)
            if verifier.identity != configuration.binary or cli.identity != configuration.binary:
                raise _runtime.DockerBackendFault("docker_target_mismatch")
        except Exception:
            raise PtyLaunchRefused from None
        transport = PtyDockerTransport(cli, verifier, execution.inputs, declarations[0], cli.home)
        backend = PtyOwnedBackend(transport, cli, storage)
        controller = PtyLaunchController(
            storage, backend, storage.instance_id, clock_ms=lambda: time.monotonic_ns() // 1_000_000
        )
        end_ms = int(end * 1000)
        outcome = controller.start(call, deadline_ms=end_ms).outcome
        if outcome == "refused":
            raise PtyLaunchRefused
        if outcome != "bootstrap_sent":
            raise _runtime.DockerBackendFault("docker_authority_required")
        return LaunchedPtyLifetime(controller.open_worker_session(deadline_ms=end_ms))

    return dispatcher.reserve_pty(open_session, deadline=deadline)


def create_configured_execution(
    *,
    owner: Ownership,
    storage: SQLiteStorage | PostgresExecutionActor,
    projects: ProjectService,
    instance_id: UUID,
    deadline: float,
) -> ExecutionCoordinator | Failure:
    """Owned startup construction; never query Docker, discover defaults or repair state."""

    def active() -> None:
        owner.check()
        if storage.owner is not owner or storage.instance_id != instance_id:
            raise _runtime.ControlFault("runtime_ownership_unconfirmed")
        if storage.snapshot().state != "ready":
            raise _runtime.StorageFault("storage_closing")

    active()
    configuration = storage.execution_backend
    if configuration is None:
        return _runtime.fresh_execution_failure("execution_unavailable")
    try:
        with owner.execution_homes(instance_id, deadline=deadline) as (metadata, lifecycle):
            built = _runtime.create_internal_execution(
                owner=owner,
                storage=storage,
                projects=projects,
                instance_id=instance_id,
                binary=configuration.binary.path,
                config=configuration.config,
                metadata_home=metadata,
                lifecycle_home=lifecycle,
                declarations=configuration.declarations,
                expected_binary=configuration.binary,
                deadline=deadline,
                guard_policy=configuration.guard
                if isinstance(configuration, GuardedDockerBackendConfiguration)
                else None,
                require_guard=True,
            )
        active()
        return built
    except _runtime.DockerBackendFault as error:
        active()  # Never disguise lost owner/storage readiness as optional backend failure.
        return _runtime.fresh_execution_failure(
            "execution_backend_capacity"
            if error.code == "docker_home_capacity"
            else "execution_backend_unavailable"
        )
