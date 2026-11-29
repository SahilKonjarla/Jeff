"""Service review and apply through the source CLI with a fake SQL/engine boundary."""

import json
import time
from pathlib import Path
from typing import Any, Literal, Never, cast
from uuid import UUID, uuid4

import pytest
from test_compose_lifecycle import _resources, _start
from test_postgres_service_lifecycle import _Database
from typer.testing import CliRunner

from jeff.application.compose_lifecycle import (
    ServiceAction,
    ServiceAttempt,
    ServiceImagePull,
    ServiceResources,
)
from jeff.application.compose_service_commands import ServiceCommands
from jeff.application.compose_service_worker import (
    HealthRelayEndpoint,
    RemovalOutcome,
    ServiceWorker,
)
from jeff.application.dispatch import DispatchReply, ProjectCall, ProjectClient
from jeff.application.runtime import RuntimeIdentityData
from jeff.application.storage import GuardedRuntimeSettings, HistorySettings, StorageReadiness
from jeff.domain.projects import Project
from jeff.infrastructure.postgres_execution_actor import PostgresExecutionActor
from jeff.infrastructure.postgres_storage import PostgresStorage
from jeff.infrastructure.runtime_state import Ownership
from jeff.interfaces.cli import create_app


@pytest.mark.parametrize(
    "uncertain_restart, removal",
    [
        (True, "unknown"),
        (False, "removed"),
        (False, "container_removed"),
        (False, "unknown"),
    ],
)
def test_review_is_separate_from_apply_and_stop_comes_from_the_journal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    uncertain_restart: bool,
    removal: RemovalOutcome,
) -> None:
    project = Project(uuid4(), tmp_path.resolve())
    monkeypatch.chdir(project.root)
    start = _start()
    start = start.model_copy(
        update={
            "target": start.target.model_copy(
                update={"project_id": project.project_id, "root": project.root},
            )
        }
    )
    resources = _resources()
    db = _Database()
    owner = uuid4()
    state = RuntimeIdentityData(pid=1, instance_id=owner)
    effects: list[str] = []
    restart_fails = False

    def forbidden() -> Never:
        raise AssertionError("No live process or database connection expected")

    storage = PostgresStorage(forbidden, RuntimeError, owner)
    monkeypatch.setattr(storage, "_transaction", db.transaction)
    journal = PostgresExecutionActor(
        cast(Ownership, object()),
        storage,
        GuardedRuntimeSettings(schema_version=4, history=HistorySettings(retention_days=30)),
        on_commit=lambda: None,
    )
    # Substitute only startup readiness: requests still use the actor's writer pool and errors.
    monkeypatch.setattr(
        journal,
        "_state",
        StorageReadiness(
            state="ready",
            backend="postgresql",
            schema_version=1,
            retention_days=30,
            settings_source="existing_file",
        ),
    )

    class Backend:
        def verify(self, action: ServiceAction, *, deadline: float) -> str:
            return action.digest

        def pull(self, attempt: ServiceAttempt, *, deadline: float) -> Literal["acquired"]:
            assert isinstance(attempt.manifest, ServiceImagePull)
            effects.append("pull")
            return "acquired"

        def create(self, attempt: ServiceAttempt, *, deadline: float) -> ServiceResources:
            effects.append("create")
            return resources

        def start(
            self, attempt: ServiceAttempt, created: ServiceResources, *, deadline: float
        ) -> ServiceResources:
            effects.append("start")
            return created

        def restart(self, attempt: ServiceAttempt, *, deadline: float) -> ServiceResources:
            effects.append("restart")
            if restart_fails:
                raise RuntimeError("Restart result unconfirmed")
            return resources

        def remove(self, attempt: ServiceAttempt, *, deadline: float) -> RemovalOutcome:
            effects.append("remove")
            return removal

        def stop(self, attempt: ServiceAttempt, *, deadline: float) -> ServiceResources:
            effects.append("stop")
            return resources

    class Relays:
        def open(
            self, attempt: ServiceAttempt, resources: ServiceResources, *, deadline: float
        ) -> HealthRelayEndpoint:
            return HealthRelayEndpoint(owner_instance_id=owner, port=53129)

        def close(self, start_job_id: UUID, *, deadline: float) -> None:
            pass

    readiness_checks: list[int] = []

    def readiness(relay: HealthRelayEndpoint, deadline: float) -> bool:
        assert relay.owner_instance_id == owner and deadline > time.monotonic()
        readiness_checks.append(relay.port)
        return removal == "removed"

    backend = Backend()
    registry_digest = "sha256:" + "c" * 64
    commands = ServiceCommands(
        journal,
        backend,
        ServiceWorker(journal, backend, owner, relays=Relays()),
        start,
        owner,
        pull_registry_digest=registry_digest,
        readiness=readiness,
    )

    class Client:
        def execute(self, call: ProjectCall) -> DispatchReply:
            assert call.operation == "service.lifecycle" and call.directory == project.root
            assert call.service_command is not None
            return DispatchReply(
                request_id=call.request_id,
                identity=state,
                result=commands.execute(
                    project, call.request_id, call.service_command, time.monotonic() + 5
                ),
            )

    app = create_app(lambda: cast(ProjectClient, Client()), forbidden)

    def cli(*args: str, code: int = 0, workflow: bool = False) -> dict[str, Any]:
        group = ["project"] if workflow else ["docker", "service"]
        result = CliRunner().invoke(app, [*group, *args, "--json"])
        assert result.exit_code == code, (result.output, result.exception)
        data = json.loads(result.stdout)
        assert isinstance(data, dict)
        return data

    try:
        db.schema_ready = False
        missing = cli("propose-start", "api", code=1)
        assert missing["error"]["code"] == "service_unavailable" and not db.authorities
        db.schema_ready = True
        db.removal_schema_ready = False
        assert cli("propose-pull", "api", code=1)["error"]["code"] == "service_unavailable"
        db.removal_schema_ready = True
        pull = cli("propose-pull", "api")["data"]
        assert pull["manifest"]["registry_digest"] == registry_digest
        cli("approve", pull["approval_id"], "--digest", pull["digest"])
        assert not effects
        cli("apply", pull["approval_id"], "--digest", pull["digest"], workflow=True, code=1)
        assert not effects
        pulled = cli("apply", pull["approval_id"], "--digest", pull["digest"])["data"]
        assert pulled["outcome"] == "acquired" and pulled["terminal_recorded"]
        assert pulled["health_relay"] is None and effects == ["pull"]
        cli("apply", pull["approval_id"], "--digest", pull["digest"], code=1)
        assert effects == ["pull"]
        effects.clear()
        reviewed = cli("up", workflow=True)["data"]
        aid, digest = reviewed["approval_id"], reviewed["digest"]
        assert digest == start.digest and reviewed["state"] == "pending"
        assert cli("apply", aid, "--digest", digest, code=1)["error"]["code"] == "service_conflict"
        cli("approve", aid, "--digest", "0" * 64, code=1)
        assert cli("approve", aid, "--digest", digest, workflow=True)["data"]["state"] == "approved"
        assert not effects and not readiness_checks
        started = cli(
            "apply", aid, "--digest", digest, workflow=True, code=0 if removal == "removed" else 1
        )
        assert started["data"]["outcome"] == "running"
        assert started["readiness"] == ("ready" if removal == "removed" else "unconfirmed")
        assert readiness_checks == [53129] and effects == ["create", "start"]
        cli("apply", aid, "--digest", digest, code=1)
        restart = cli("propose-restart", reviewed["job_id"])["data"]
        assert restart["manifest"]["action"] == "restart" and restart["digest"] != digest
        assert restart["manifest"]["original"] == reviewed["manifest"]
        cli("approve", restart["approval_id"], "--digest", restart["digest"])
        assert effects == ["create", "start"]
        restart_fails = uncertain_restart
        response = cli(
            "apply",
            restart["approval_id"],
            "--digest",
            restart["digest"],
            code=1 if uncertain_restart else 0,
        )["data"]
        assert response["outcome"] == ("unknown" if uncertain_restart else "running")
        assert response["terminal_recorded"]
        cli("apply", restart["approval_id"], "--digest", restart["digest"], code=1)
        if uncertain_restart:
            assert response["health_relay"] is None and effects == ["create", "start", "restart"]
            return
        cli("propose-remove", reviewed["job_id"], code=1)
        stop = cli("down", reviewed["job_id"], workflow=True)["data"]
        assert stop["manifest"]["resources"] == resources.model_dump(mode="json")
        assert stop["manifest"]["start_manifest_digest"] == digest
        assert effects == ["create", "start", "restart"]
        cli("approve", stop["approval_id"], "--digest", stop["digest"])
        stopped = cli("apply", stop["approval_id"], "--digest", stop["digest"], workflow=True)
        assert stopped["data"]["outcome"] == "stopped" and "readiness" not in stopped
        assert effects == ["create", "start", "restart", "stop"]
        cli("propose-restart", reviewed["job_id"], code=1)
        db.removal_schema_ready = False
        assert (
            cli("propose-remove", reviewed["job_id"], code=1)["error"]["code"]
            == "service_unavailable"
        )
        db.removal_schema_ready = True
        remove = cli("down", reviewed["job_id"], "--remove", workflow=True)["data"]
        assert remove["manifest"]["stop_job_id"] == stop["job_id"]
        assert remove["manifest"]["stop_manifest_digest"] == stop["digest"]
        cli("approve", remove["approval_id"], "--digest", remove["digest"])
        assert effects == ["create", "start", "restart", "stop"]
        result = cli(
            "apply",
            remove["approval_id"],
            "--digest",
            remove["digest"],
            code=0 if removal == "removed" else 1,
            workflow=True,
        )["data"]
        assert result["outcome"] == removal and result["terminal_recorded"]
        cli("apply", remove["approval_id"], "--digest", remove["digest"], code=1)
        cli("propose-remove", reviewed["job_id"], code=1)
        assert effects == ["create", "start", "restart", "stop", "remove"]
    finally:
        journal.close()
