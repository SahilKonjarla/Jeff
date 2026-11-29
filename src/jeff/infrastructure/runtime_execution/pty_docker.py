"""Fixed ARM64 guest adapter used behind the reviewed terminal worker.

The packaged guest files are pinned by byte digest in guard_artifacts.py.
Changing comments in those files still requires rebuilding and requalifying
those artifacts; use the runtime execution README for guest design notes.
"""

import os
import stat
from pathlib import Path

from jeff.application.execution import (
    DockerBackendFault,
    DockerTargetDeclaration,
    DockerTargetVerifier,
    GuardedExecutionManifest,
    PreparedInputVerifier,
    VerifiedDockerTarget,
)
from jeff.application.execution.prepared_inputs import PreparedInputBinding
from jeff.application.execution.pty_authority import PtyAuthorityResult, PtyManifest
from jeff.infrastructure.docker_cli.lifecycle import DockerLifecycleCLI
from jeff.infrastructure.docker_cli.transport import _safe_ancestors

from .guard_artifacts import pty_artifact_paths
from .policy import _mapping
from .pty_admission import stage_pty_review
from .pty_owned_backend import _Capture

_GUEST_ARGV = ["-I", "-B", "/opt/jeff/pty_guest_candidate.py"]


class PtyDockerTransport:
    def __init__(
        self,
        cli: DockerLifecycleCLI,
        verifier: DockerTargetVerifier,
        inputs: PreparedInputVerifier,
        declaration: DockerTargetDeclaration,
        review_directory: Path,
    ) -> None:
        self._cli, self._verifier, self._inputs = cli, verifier, inputs
        self._declaration, self._directory = declaration, review_directory
        self._target: VerifiedDockerTarget | None = None
        self._socket: tuple[int, ...] | None = None
        self._binding: PreparedInputBinding | None = None
        self._review: Path | None = None
        self._artifacts: tuple[Path, ...] = ()

    def verify(
        self, manifest: PtyManifest, job: GuardedExecutionManifest, *, deadline: float
    ) -> str:
        if self._target is not None or self._declaration.profile != job.profile:
            raise DockerBackendFault("docker_target_mismatch")
        socket = self._cli._socket(job.profile.endpoint)
        target = self._verifier.verify_target(self._declaration, deadline=deadline)
        self._socket, self._target = socket, target
        self.check_target(job, deadline=deadline)
        binding = self._inputs.verify(job.original, deadline=deadline)
        if (binding.snapshot_id, binding.inventory_digest) != (
            job.inputs.snapshot_id,
            job.inputs.digest,
        ):
            raise DockerBackendFault("docker_target_mismatch")
        self._binding = binding
        return manifest.digest

    def check_target(self, job: GuardedExecutionManifest, *, deadline: float) -> None:
        target, p = self._target, job.profile
        self._cli.check()
        if (
            target is None
            or self._socket is None
            or target.binary != self._cli.identity
            or (
                target.profile_digest,
                target.endpoint,
                target.engine_id,
                target.image_id,
                target.platform,
            )
            != (p.fingerprint, p.endpoint, p.engine_id, p.image_id, p.platform)
            or self._cli._socket(p.endpoint) != self._socket
            or self._cli.engine_id(p.endpoint, deadline=deadline) != target.engine_id
            or self._cli._socket(p.endpoint) != self._socket
        ):
            raise DockerBackendFault("docker_target_mismatch")

    def create(
        self,
        claim: PtyAuthorityResult,
        job: GuardedExecutionManifest,
        labels: dict[str, str],
        *,
        artifacts: tuple[Path, ...],
        deadline: float,
    ) -> str:
        target, binding = self._target, self._binding
        if (
            target is None
            or binding is None
            or self._review is not None
            or claim.launch_claim is None
        ):
            raise DockerBackendFault("docker_authority_required")
        if self._inputs.verify(job.original, deadline=deadline) != binding:
            raise DockerBackendFault("docker_target_mismatch")
        self.check_target(job, deadline=deadline)
        directory = self._directory / f"pty-{claim.launch_claim}"
        try:
            _safe_ancestors(self._directory, deadline=deadline)
            with os.scandir(self._directory) as entries:
                for count, _ in enumerate(entries, start=1):
                    if count >= 32:
                        raise DockerBackendFault("docker_home_capacity")
            directory.mkdir(mode=0o700)
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                opened = os.fstat(fd)
                if (
                    opened.st_uid != os.geteuid()
                    or stat.S_IMODE(opened.st_mode) & ~0o700
                    or not os.path.samestat(opened, directory.lstat())
                ):
                    raise DockerBackendFault("docker_unsafe_configuration")
                os.fchmod(fd, 0o700)  # The daemon umask can strip owner execute on mkdir.
                os.fsync(fd)
                if not os.path.samestat(os.fstat(fd), directory.lstat()):
                    raise DockerBackendFault("docker_unsafe_configuration")
            finally:
                os.close(fd)
        except OSError:
            raise DockerBackendFault("docker_unsafe_configuration") from None
        self._review = stage_pty_review(directory, claim, deadline=deadline)
        self._artifacts = artifacts
        self.check_target(job, deadline=deadline)
        return self._cli.create_pty(
            claim, job, target, binding, self._review, labels, deadline=deadline
        )

    def check_config(
        self,
        raw: dict[str, object],
        claim: PtyAuthorityResult,
        job: GuardedExecutionManifest,
        *,
        deadline: float,
    ) -> None:
        target, binding, review = self._target, self._binding, self._review
        p = job.profile
        manifest = claim.record.manifest
        if not isinstance(manifest, PtyManifest):
            raise DockerBackendFault("docker_authority_required")
        artifacts = pty_artifact_paths(
            p.platform, manifest.grant.pty_backend_digest, deadline=deadline
        )
        if target is None or binding is None or review is None or artifacts != self._artifacts:
            raise DockerBackendFault("docker_policy_mismatch")
        cfg = _mapping(raw.get("Config"))
        host = _mapping(raw.get("HostConfig"))
        env = cfg.get("Env")
        if (
            raw.get("Image") != p.image_id
            or raw.get("Path") != p.executable
            or raw.get("Args") != _GUEST_ARGV
            or cfg.get("Entrypoint") != [p.executable]
            or cfg.get("Cmd") != _GUEST_ARGV
            or cfg.get("User") != "65532:65532"
            or cfg.get("WorkingDir") != "/project"
            or cfg.get("StopSignal") != "SIGTERM"
            or cfg.get("Tty") is not False
            or cfg.get("Healthcheck") not in (None, {"Test": ["NONE"]})
            or any(
                cfg.get(k) is not True
                for k in ("OpenStdin", "AttachStdin", "AttachStdout", "AttachStderr")
            )
            or not isinstance(env, list)
            or not all(isinstance(v, str) for v in env)
            or sorted(env) != sorted(f"{k}={v}" for k, v in target.effective_environment)
        ):
            raise DockerBackendFault("docker_policy_mismatch")
        fixed = {
            "NetworkMode": "none",
            "IpcMode": "private",
            "CgroupnsMode": "private",
            "Memory": p.memory_bytes,
            "MemorySwap": p.memory_bytes,
            "NanoCpus": p.cpu_millis * 1_000_000,
            "PidsLimit": p.pids,
            "ShmSize": 4194304,
            "CapDrop": ["ALL"],
            "ReadonlyRootfs": True,
            "Privileged": False,
            "AutoRemove": False,
            "PublishAllPorts": False,
            "Init": False,
        }
        if (
            any(type(host.get(k)) is not type(v) or host.get(k) != v for k, v in fixed.items())
            or any(
                host.get(k) not in (None, [], {})
                for k in (
                    "CapAdd",
                    "Devices",
                    "DeviceRequests",
                    "DeviceCgroupRules",
                    "PortBindings",
                    "Links",
                    "VolumesFrom",
                    "ExtraHosts",
                    "Binds",
                    "Tmpfs",
                )
            )
            or host.get("PidMode") not in ("", "private")
            or host.get("UTSMode") not in ("", "private")
            or host.get("UsernsMode") not in (None, "", "private")
            or host.get("Runtime") not in ("", "runc")
            or host.get("SecurityOpt") not in (["no-new-privileges"], ["no-new-privileges=true"])
            or _mapping(host.get("RestartPolicy")).get("Name") != "no"
            or _mapping(host.get("LogConfig")).get("Type") != "none"
        ):
            raise DockerBackendFault("docker_policy_mismatch")
        expected = {"/project": str(binding.path), "/opt/jeff/pty_review.json": str(review)}
        expected.update(
            {f"/opt/jeff/{path.name.removesuffix('.guest')}": str(path) for path in artifacts}
        )
        mounts = raw.get("Mounts")
        if not isinstance(mounts, list) or len(mounts) != len(expected):
            raise DockerBackendFault("docker_policy_mismatch")
        for item in mounts:
            mount = _mapping(item)
            dest = mount.get("Destination")
            if (
                not isinstance(dest, str)
                or dest not in expected
                or mount.get("Source") != expected.pop(dest)
                or mount.get("Type") != "bind"
                or mount.get("RW") is not False
                or mount.get("Propagation") != "rprivate"
            ):
                raise DockerBackendFault("docker_policy_mismatch")

    def attach(self, capture: _Capture, *, deadline: float) -> None:
        job, birth = capture.job, capture.birth
        if job is None or birth is None or capture.process is not None:
            raise DockerBackendFault("docker_ownership_unconfirmed")
        self.check_target(job, deadline=deadline)
        self._cli.start_pty_attachment(
            job.profile.endpoint,
            birth.container_id,
            deadline=deadline,
            retain=capture.retain_process,
        )
