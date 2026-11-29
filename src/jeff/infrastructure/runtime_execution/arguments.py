"""Fixed container create arguments, scratch limits and ownership labels."""

from pathlib import Path
from uuid import UUID

from jeff.application.execution import (
    DockerBackendFault,
    DockerLaunchIntent,
    GuardedExecutionManifest,
    guard_arguments,
)
from jeff.application.execution.docker_target import VerifiedDockerTarget
from jeff.application.execution.prepared_inputs import PreparedInputBinding
from jeff.application.execution.pty_authority import PtyAuthorityResult, PtyManifest

from .guard_artifacts import pty_artifact_paths, resource_path


def ownership_labels(intent: DockerLaunchIntent) -> dict[str, str]:
    return {
        "jeff.job": str(intent.record.job_id),
        "jeff.claim": str(intent.record.claim_id),
        "jeff.attempt": str(intent.attempt_id),
        "jeff.nonce": intent.nonce,
    }


def scratch_options(intent: DockerLaunchIntent) -> str:
    return (
        f"rw,noexec,nosuid,nodev,size={intent.record.manifest.profile.scratch_bytes},"
        "nr_inodes=4096,uid=65532,gid=65532,mode=0700"
    )


def pty_create_arguments(
    claim: PtyAuthorityResult,
    job: GuardedExecutionManifest,
    target: VerifiedDockerTarget,
    inputs: PreparedInputBinding,
    review: Path,
    labels: dict[str, str],
    *,
    deadline: float,
) -> tuple[str, ...]:
    """Build fixed Create argv; callers must supply a verified staged review and owned claim."""
    record, profile = claim.record, job.profile
    if not isinstance(record.manifest, PtyManifest):
        raise DockerBackendFault("docker_authority_required")
    grant = record.manifest.grant
    nonce = labels.get("jeff.nonce", "")
    if (
        claim.launch_claim is None
        or not isinstance(record.claim_id, UUID)
        or job.fingerprint != grant.job_manifest_digest
        or job.argv != grant.argv
        or (record.project_id, record.canonical_root)
        != (profile.project_id, profile.canonical_root)
        or grant.lifetime_ms > profile.timeout_seconds * 1000
        or (
            target.profile_digest,
            target.endpoint,
            target.engine_id,
            target.image_id,
            target.platform,
        )
        != (
            profile.fingerprint,
            profile.endpoint,
            profile.engine_id,
            profile.image_id,
            profile.platform,
        )
        or (inputs.snapshot_id, inputs.inventory_digest)
        != (job.inputs.snapshot_id, job.inputs.digest)
        or labels
        != {"jeff.job": str(record.job_id), "jeff.claim": str(record.claim_id), "jeff.nonce": nonce}
        or len(nonce) != 32
        or any(ch not in "0123456789abcdef" for ch in nonce)
        or review.name != "pty_review.json"
    ):
        raise DockerBackendFault("docker_authority_required")
    artifacts = pty_artifact_paths(profile.platform, grant.pty_backend_digest, deadline=deadline)

    def mount(source: Path, dest: str) -> str:
        if (
            not source.is_absolute()
            or ".." in source.parts
            or any(ch in str(source) for ch in ',"\n\r')
        ):
            raise DockerBackendFault("docker_unsafe_configuration")
        return f"type=bind,source={source},target={dest},readonly,bind-propagation=rprivate"

    args = [
        "create",
        "--pull=never",
        "--read-only",
        "--network",
        "none",
        "--ipc",
        "private",
        "--cgroupns",
        "private",
        "--user",
        "65532:65532",
        "--workdir",
        "/project",
        "--entrypoint",
        grant.argv[0],
        "--cap-drop=ALL",
        "--security-opt",
        "no-new-privileges=true",
        "--log-driver",
        "none",
        "--restart",
        "no",
        "--no-healthcheck",
        "--stop-signal",
        "SIGTERM",
        "--memory",
        str(profile.memory_bytes),
        "--memory-swap",
        str(profile.memory_bytes),
        "--cpus",
        f"{profile.cpu_millis / 1000:.3f}",
        "--pids-limit",
        str(profile.pids),
        "--shm-size",
        "4194304",
        "--init=false",
        "--interactive",
        "--attach=stdin",
        "--attach=stdout",
        "--attach=stderr",
        "--mount",
        mount(inputs.path, "/project"),
        "--mount",
        mount(review, "/opt/jeff/pty_review.json"),
    ]
    for path, name in zip(
        artifacts, ("pty_guest_candidate.py", "pty_fixture.py", "pty_child"), strict=True
    ):
        args.extend(("--mount", mount(path, f"/opt/jeff/{name}")))
    for name, value in labels.items():
        args.extend(("--label", f"{name}={value}"))
    for name, value in target.effective_environment:
        args.extend(("--env", f"{name}={value}"))
    args.extend(("--", profile.image_id, "-I", "-B", "/opt/jeff/pty_guest_candidate.py"))
    return tuple(args)


def create_arguments(intent: DockerLaunchIntent) -> tuple[str, ...]:
    """Fixed policy argv, not a pass-through Docker flag/shell surface."""
    p = intent.record.manifest.profile
    result = [
        "create",
        "--pull=never",
        "--name",
        "jeff-" + str(intent.attempt_id),
        "--read-only",
        "--network",
        "none",
        "--ipc",
        "private",
        "--cgroupns",
        "private",
        "--user",
        "65532:65532",
        "--workdir",
        "/project",
        "--entrypoint",
        p.executable,
        "--cap-drop=ALL",
        "--security-opt",
        "no-new-privileges=true",
        "--log-driver",
        "none",
        "--restart",
        "no",
        "--no-healthcheck",
        "--stop-signal",
        "SIGTERM",
        "--memory",
        str(p.memory_bytes),
        "--memory-swap",
        str(p.memory_bytes),
        "--cpus",
        f"{p.cpu_millis / 1000:.3f}",
        "--pids-limit",
        str(p.pids),
        "--shm-size",
        "4194304",
        "--tmpfs",
        "/scratch:" + scratch_options(intent),
        "--mount",
        f"type=bind,source={intent.inputs.path},target=/project,readonly,bind-propagation=rprivate",
    ]
    for key, value in ownership_labels(intent).items():
        result.extend(("--label", f"{key}={value}"))
    for key, value in intent.target.effective_environment:
        result.extend(("--env", f"{key}={value}"))
    action = intent.record.manifest
    if isinstance(action, GuardedExecutionManifest):
        entrypoint = result.index("--entrypoint") + 1
        result[entrypoint] = action.artifact.container_executable
        result.extend(
            (
                "--init=false",
                "--interactive",
                "--attach=stdin",
                "--attach=stdout",
                "--attach=stderr",
                "--mount",
                f"type=bind,source={resource_path(action.artifact)},"
                f"target={action.artifact.container_executable},readonly,"
                "bind-propagation=rprivate",
            )
        )
        result.extend((p.image_id, *guard_arguments(action)))
    else:
        result.extend((p.image_id, *action.argv[1:]))
    return tuple(result)
