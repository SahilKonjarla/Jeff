"""The fixed guest bundle is verified without executing any artifact."""

import hashlib
import time
import tomllib
from pathlib import Path

import pytest

from jeff.application.execution import DockerBackendFault
from jeff.infrastructure.runtime_execution import guard_artifacts


@pytest.mark.parametrize(
    "fault", [None, "digest", "platform", "missing", "changed", "mode", "symlink"]
)
def test_every_installed_guest_artifact_must_match(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str | None,
) -> None:
    pins = []
    paths = []
    for name, executable in (("guest.py", False), ("fixture.py", False), ("child", True)):
        path = tmp_path / (name + ".guest")
        payload = name.encode()
        pins.append((name, hashlib.sha256(payload).hexdigest(), len(payload), executable))
        paths.append(path)
        path.write_bytes(payload)
        path.chmod(0o755 if executable else 0o644)
    monkeypatch.setattr(guard_artifacts, "_RESOURCE", tmp_path)
    monkeypatch.setattr(guard_artifacts, "_PTY_ARTIFACTS", tuple(pins))
    # The production ancestor check is covered by the existing Docker transport tests.
    monkeypatch.setattr(guard_artifacts, "_safe_ancestors", lambda *_a, **_kw: None)
    child = paths[-1]
    if fault == "missing":
        child.unlink()
    elif fault == "changed":
        child.write_bytes(b"other")
    elif fault == "mode":
        child.chmod(0o644)
    elif fault == "symlink":
        replacement = child.rename(tmp_path / "replacement")
        child.symlink_to(replacement)
    digest = "f" * 64 if fault == "digest" else guard_artifacts.pty_artifact_digest()
    platform = "linux/amd64" if fault == "platform" else "linux/arm64"
    deadline = time.monotonic() + 5
    if fault is None:
        assert guard_artifacts.pty_artifact_paths(platform, digest, deadline=deadline) == tuple(
            paths
        )
    else:
        with pytest.raises(DockerBackendFault):
            guard_artifacts.pty_artifact_paths(platform, digest, deadline=deadline)


def test_proof_bytes_are_present_and_declared_as_package_data() -> None:
    root = Path(__file__).resolve().parents[2]
    settings = tomllib.loads((root / "pyproject.toml").read_text())
    declared = settings["tool"]["setuptools"]["package-data"][
        "jeff.infrastructure.runtime_execution"
    ]
    paths = guard_artifacts.pty_artifact_paths(
        "linux/arm64",
        guard_artifacts.pty_artifact_digest(),
        deadline=time.monotonic() + 5,
    )
    assert len(paths) == 3 and all(path.name in declared for path in paths)
