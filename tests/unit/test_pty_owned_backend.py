"""Original Create, attachment and cancellation use one private capture."""

import io
import json
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest
from test_guard_execution import guarded as _guarded_fixture

from jeff.application.execution import (
    DockerBackendFault,
    DockerLifecycleBackend,
    GuardedExecutionManifest,
)
from jeff.application.execution.docker_target import (
    DockerCLIIdentity,
    DockerTargetDeclaration,
    VerifiedDockerTarget,
)
from jeff.application.execution.prepared_inputs import PreparedInputBinding
from jeff.application.execution.pty_authority import (
    PtyAuthorityRecord,
    PtyAuthorityResult,
    PtyContainerBirth,
    PtyManifest,
)
from jeff.application.execution.pty_session import FIXTURE_ARGV, PtyGrant
from jeff.domain.execution import AuthorityState
from jeff.infrastructure.docker_cli.lifecycle import DockerLifecycleCLI
from jeff.infrastructure.runtime_execution.pty_admission import stage_pty_review
from jeff.infrastructure.runtime_execution.pty_docker import PtyDockerTransport
from jeff.infrastructure.runtime_execution.pty_owned_backend import (
    PtyControlJournal,
    PtyOwnedBackend,
    VerifiedPtyTransport,
    _Capture,
)

guarded = _guarded_fixture


@pytest.mark.parametrize(
    "fault",
    [None, "birth_ack", "birth_changed", "foreign_capture", "stop_ack", "exit", "wrong_exit"],
)
def test_original_birth_is_journalled_before_attach_and_used_at_stop(
    guarded: GuardedExecutionManifest,
    fault: str | None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = guarded.model_dump()
    payload["original"]["argv"] = FIXTURE_ARGV
    job = GuardedExecutionManifest.model_validate(payload)
    project, root = job.profile.project_id, job.profile.canonical_root
    manifest = PtyManifest(
        kind="interactive_pty_v1",
        project_id=project,
        canonical_root=root,
        session_id=uuid4(),
        grant=PtyGrant(
            job_manifest_digest=job.fingerprint, pty_backend_digest="b" * 64, lifetime_ms=1000
        ),
    )
    claim_id = uuid4()
    record = PtyAuthorityRecord(
        proposal_id=uuid4(),
        approval_id=uuid4(),
        job_id=uuid4(),
        project_id=project,
        canonical_root=root,
        owner_instance_id=uuid4(),
        manifest=manifest,
        manifest_digest=manifest.digest,
        state=AuthorityState.CONSUMED,
        created_at_ms=1,
        expires_at_ms=100,
        claim_id=claim_id,
        claim_state="claimed",
        claimed_at_ms=2,
    )
    claim = PtyAuthorityResult(record=record, launch_claim=claim_id)
    deadline = time.monotonic() + 5
    cid = "c" * 64
    created = "2026-01-01T00:00:00Z"
    trace: list[str] = []
    expected_labels: dict[str, str] = {}
    state = "created"
    birth_seen: PtyContainerBirth | None = None

    paths = tuple(
        Path("/fixture/installed") / name
        for name in (
            "pty_guest_candidate.py",
            "pty_fixture.py",
            "pty_child",
        )
    )

    def verify_artifacts(platform: str, digest: str, *, deadline: float) -> tuple[Path, ...]:
        assert (platform, digest) == (job.profile.platform, manifest.grant.pty_backend_digest)
        return paths

    monkeypatch.setattr(
        "jeff.infrastructure.runtime_execution.pty_owned_backend.pty_artifact_paths",
        verify_artifacts,
    )

    class Transport:
        def verify(
            self, actual: PtyManifest, binding: GuardedExecutionManifest, *, deadline: float
        ) -> str:
            assert (actual, binding) == (manifest, job)
            return manifest.digest

        def check_target(self, binding: GuardedExecutionManifest, *, deadline: float) -> None:
            assert binding is job

        def create(
            self,
            actual: PtyAuthorityResult,
            binding: GuardedExecutionManifest,
            labels: dict[str, str],
            *,
            artifacts: tuple[Path, ...],
            deadline: float,
        ) -> str:
            assert actual is claim and binding is job and artifacts == paths
            expected_labels.update(labels)
            trace.append("create")
            return cid

        def check_config(
            self,
            raw: dict[str, object],
            actual: PtyAuthorityResult,
            binding: GuardedExecutionManifest,
            *,
            deadline: float,
        ) -> None:
            assert raw["Id"] == cid and actual is claim and binding is job

        def attach(self, original: _Capture, *, deadline: float) -> None:
            nonlocal state
            assert original is capture and original.birth is not None
            trace.append("attach")
            original.stdin, original.stdout, original.stderr = (
                io.BytesIO(),
                io.BytesIO(),
                io.BytesIO(),
            )
            state = "running"
            original.process = cast(
                subprocess.Popen[bytes], SimpleNamespace(wait=lambda *, timeout: 0)
            )

    class Docker:
        def inspect(self, endpoint: str, identifier: str, *, deadline: float) -> dict[str, object]:
            assert (endpoint, identifier) == (job.profile.endpoint, cid)
            return {
                "Id": cid,
                "Created": "2026-01-02T00:00:00Z"
                if fault == "birth_changed" and birth_seen
                else created,
                "Config": {"Labels": expected_labels},
                "State": {
                    "Status": state,
                    "Running": state == "running",
                    "Pid": 0,
                    "ExitCode": 1 if fault == "wrong_exit" else 0,
                },
            }

        def stop(self, endpoint: str, identifier: str, *, deadline: float) -> None:
            nonlocal state
            assert (endpoint, identifier, state) == (job.profile.endpoint, cid, "running")
            trace.append("stop")
            state = "exited"
            if fault == "stop_ack":
                raise OSError("synthetic stop acknowledgement loss")

        def remove(self, endpoint: str, identifier: str, *, deadline: float) -> None:
            nonlocal state
            assert (endpoint, identifier, state) == (job.profile.endpoint, cid, "exited")
            trace.append("remove")
            state = "removed"

        def absent(self, endpoint: str, identifier: str, *, deadline: float) -> bool:
            assert (endpoint, identifier) == (job.profile.endpoint, cid)
            trace.append("absent")
            return state == "removed"

    class Journal:
        def record_pty_control(
            self,
            actual: PtyAuthorityResult,
            birth: PtyContainerBirth,
            phase: str,
            *,
            deadline: float,
            exit_code: int | None = None,
        ) -> None:
            assert exit_code == (0 if phase in ("remove_intent", "exited") else None)
            nonlocal birth_seen
            assert actual is claim
            assert (birth.engine_id, birth.container_id, birth.created_at) == (
                job.profile.engine_id,
                cid,
                created,
            )
            trace.append(phase)
            if phase == "created":
                if fault == "birth_ack":
                    raise OSError("synthetic birth acknowledgement loss")
                birth_seen = birth
            else:
                assert birth is birth_seen

    if fault is None:
        from jeff.infrastructure.runtime_execution import arguments

        monkeypatch.setattr(arguments, "pty_artifact_paths", verify_artifacts)
        profile = job.profile
        cli = object.__new__(DockerLifecycleCLI)
        cli.identity = DockerCLIIdentity(path=Path("/fixture/docker"), sha256="b" * 64, size=4096)
        target = VerifiedDockerTarget(
            declaration_digest="e" * 64,
            profile_digest=profile.fingerprint,
            binary=cli.identity,
            endpoint=profile.endpoint,
            engine_id=profile.engine_id,
            image_id=profile.image_id,
            platform=profile.platform,
            client_version="29",
            server_version="29",
            image_configuration_digest="f" * 64,
            effective_environment=(),
        )
        inputs = PreparedInputBinding(
            snapshot_id=job.inputs.snapshot_id,
            inventory_digest=job.inputs.digest,
            path=Path("/fixture/prepared"),
        )
        dispatches: list[tuple[str, ...]] = []

        def control(
            argv: tuple[str, ...],
            *,
            endpoint: str,
            deadline: float,
            observe_reply: Callable[[bytes], None],
        ) -> None:
            assert endpoint == profile.endpoint and argv[-5:] == (
                "--",
                profile.image_id,
                "-I",
                "-B",
                "/opt/jeff/pty_guest_candidate.py",
            )
            assert "--pull=never" in argv and "--read-only" in argv and "--tty" not in argv
            assert all(
                argv[i + 1].endswith(",readonly,bind-propagation=rprivate")
                for i, option in enumerate(argv)
                if option == "--mount"
            )
            assert argv.count("--mount") == 5
            dispatches.append(argv)
            observe_reply(cid.encode())

        monkeypatch.setattr(cli, "_control", control)
        labels = {
            "jeff.job": str(record.job_id),
            "jeff.claim": str(claim_id),
            "jeff.nonce": "e" * 32,
        }
        assert (
            cli.create_pty(
                claim,
                job,
                target,
                inputs,
                Path("/fixture/pty_review.json"),
                labels,
                deadline=deadline,
            )
            == cid
        )
        with pytest.raises(DockerBackendFault):
            cli.create_pty(
                claim,
                job,
                target,
                inputs,
                Path("/fixture/bad,path/pty_review.json"),
                labels,
                deadline=deadline,
            )
        assert len(dispatches) == 1

        monkeypatch.setattr(
            "jeff.infrastructure.runtime_execution.pty_admission._safe_ancestors",
            lambda *_a, **_kw: None,
        )
        directory = tmp_path / "review"
        directory.mkdir(mode=0o700)
        monkeypatch.setattr(cli, "check", lambda: None)
        monkeypatch.setattr(cli, "_socket", lambda endpoint: (1,))
        monkeypatch.setattr(cli, "engine_id", lambda endpoint, *, deadline: profile.engine_id)
        concrete = PtyDockerTransport(
            cli,
            SimpleNamespace(verify_target=lambda _decl, **_kw: target),
            SimpleNamespace(verify=lambda _job, **_kw: inputs),
            DockerTargetDeclaration(profile=profile),
            directory,
        )
        assert concrete.verify(manifest, job, deadline=deadline) == manifest.digest
        mkdir = Path.mkdir

        def daemon_mkdir(
            path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False
        ) -> None:
            mkdir(path, mode & ~0o100 if path.parent == directory else mode, parents, exist_ok)

        monkeypatch.setattr(Path, "mkdir", daemon_mkdir)
        assert concrete.create(claim, job, labels, artifacts=paths, deadline=deadline) == cid
        review_path = directory / f"pty-{claim_id}" / "pty_review.json"
        assert review_path.parent.stat().st_mode & 0o777 == 0o700
        review_data = json.loads(review_path.read_bytes())
        assert set(review_data) == {"approval", "claim_id"}
        assert review_data["approval"]["session_id"] == str(manifest.session_id)
        assert review_data["claim_id"] == str(claim_id)
        assert review_path.stat().st_mode & 0o777 == 0o444
        with pytest.raises(ValueError):
            stage_pty_review(review_path.parent, claim, deadline=deadline)
        assert len(dispatches) == 2

        monkeypatch.setattr(
            "jeff.infrastructure.runtime_execution.pty_docker.pty_artifact_paths", verify_artifacts
        )
        argv = ["-I", "-B", "/opt/jeff/pty_guest_candidate.py"]
        config: dict[str, object] = {
            "Entrypoint": [profile.executable],
            "Cmd": argv,
            "User": "65532:65532",
            "WorkingDir": "/project",
            "StopSignal": "SIGTERM",
            "Tty": False,
            "OpenStdin": True,
            "AttachStdin": True,
            "AttachStdout": True,
            "AttachStderr": True,
            "Env": [],
        }
        host: dict[str, object] = {
            "NetworkMode": "none",
            "IpcMode": "private",
            "CgroupnsMode": "private",
            "Memory": profile.memory_bytes,
            "MemorySwap": profile.memory_bytes,
            "NanoCpus": profile.cpu_millis * 1_000_000,
            "PidsLimit": profile.pids,
            "ShmSize": 4194304,
            "CapDrop": ["ALL"],
            "ReadonlyRootfs": True,
            "Privileged": False,
            "AutoRemove": False,
            "PublishAllPorts": False,
            "Init": False,
            "PidMode": "",
            "UTSMode": "",
            "Runtime": "runc",
            "SecurityOpt": ["no-new-privileges=true"],
            "RestartPolicy": {"Name": "no"},
            "LogConfig": {"Type": "none"},
        }
        mounts: list[dict[str, object]] = [
            {
                "Type": "bind",
                "RW": False,
                "Propagation": "rprivate",
                "Source": str(source),
                "Destination": dest,
            }
            for source, dest in [
                (inputs.path, "/project"),
                (review_path, "/opt/jeff/pty_review.json"),
                *((path, f"/opt/jeff/{path.name}") for path in paths),
            ]
        ]
        raw: dict[str, object] = {
            "Image": profile.image_id,
            "Path": profile.executable,
            "Args": argv,
            "Config": config,
            "HostConfig": host,
            "Mounts": mounts,
        }
        concrete.check_config(raw, claim, job, deadline=deadline)
        for obj, key, bad in (
            (config, "Tty", True),
            (host, "NetworkMode", "host"),
            (mounts[0], "RW", True),
        ):
            old = obj[key]
            obj[key] = bad
            with pytest.raises(DockerBackendFault, match="docker_policy_mismatch"):
                concrete.check_config(raw, claim, job, deadline=deadline)
            obj[key] = old

    backend = PtyOwnedBackend(
        cast(VerifiedPtyTransport, Transport()),
        cast(DockerLifecycleBackend, Docker()),
        cast(PtyControlJournal, Journal()),
    )
    assert backend.verify(manifest, job, deadline=deadline) == manifest.digest
    capture = backend.capture_slot()
    if fault in ("birth_ack", "birth_changed"):
        with pytest.raises(OSError if fault == "birth_ack" else DockerBackendFault):
            backend.open_non_tty(capture, claim, job, deadline=deadline)
        with pytest.raises(DockerBackendFault):
            backend.open_non_tty(capture, claim, job, deadline=deadline)
        assert trace == ["create", "created"]
        return

    backend.open_non_tty(capture, claim, job, deadline=deadline)
    backend.verify_attachment(capture, record, job, deadline=deadline)
    if fault == "foreign_capture":
        assert not backend.stop_owned(type(capture)(), record, job, deadline=deadline)
        assert trace == ["create", "created", "attach"]
        return

    if fault in ("exit", "wrong_exit"):
        state = "exited"
        outcome = backend.finish_owned(capture, record, job, 0, deadline=deadline)
        assert outcome.outcome == ("exited" if fault == "exit" else "unknown")
        assert not backend.stop_owned(capture, record, job, deadline=deadline)
        assert trace == ["create", "created", "attach"] + (
            ["remove_intent", "remove", "absent", "exited"] if fault == "exit" else []
        )
        return

    assert backend.stop_owned(capture, record, job, deadline=deadline) is (fault is None)
    assert not backend.stop_owned(capture, record, job, deadline=deadline)
    assert trace == ["create", "created", "attach", "intent", "stop"] + (
        ["remove", "absent", "cancelled"] if fault is None else []
    )


@pytest.mark.parametrize("drift", [False, True])
def test_real_attachment_adapter_retains_original_process_before_socket_recheck(
    monkeypatch: pytest.MonkeyPatch, drift: bool
) -> None:
    endpoint, cid = "unix:///fixture/docker.sock", "c" * 64
    transport = object.__new__(DockerLifecycleCLI)
    transport.binary, transport.config = Path("/fixture/docker"), Path("/fixture/config")
    monkeypatch.setattr(transport, "check", lambda: None)
    monkeypatch.setattr(transport, "_environment", lambda: {"HOME": "/fixture"})
    sockets = iter([(1,), (2,) if drift else (1,)])
    monkeypatch.setattr(transport, "_socket", lambda target: next(sockets))
    seen: list[subprocess.Popen[bytes]] = []
    blocked: list[tuple[int, bool]] = []
    process = SimpleNamespace(
        **{
            name: SimpleNamespace(fileno=lambda fd=fd: fd)
            for name, fd in zip(("stdin", "stdout", "stderr"), (3, 4, 5), strict=True)
        }
    )

    def spawn(argv: list[str], **options: object) -> SimpleNamespace:
        assert argv == [
            str(transport.binary),
            "--config",
            str(transport.config),
            "--host",
            endpoint,
            "container",
            "start",
            "--attach",
            "--interactive",
            "--",
            cid,
        ]
        assert options == {
            "cwd": transport.config,
            "env": {"HOME": "/fixture"},
            "close_fds": True,
            "stdin": -1,
            "stdout": -1,
            "stderr": -1,
        }
        return process

    module = "jeff.infrastructure.docker_cli.lifecycle"
    monkeypatch.setattr(f"{module}.subprocess.Popen", spawn)
    monkeypatch.setattr(f"{module}.os.set_blocking", lambda fd, mode: blocked.append((fd, mode)))
    deadline = time.monotonic() + 5
    if drift:
        with pytest.raises(DockerBackendFault, match="docker_target_mismatch"):
            transport.start_pty_attachment(endpoint, cid, retain=seen.append, deadline=deadline)
    else:
        transport.start_pty_attachment(endpoint, cid, retain=seen.append, deadline=deadline)
    assert seen == [process]
    assert blocked == ([] if drift else [(3, False), (4, False), (5, False)])
