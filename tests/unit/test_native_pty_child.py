"""Offline signing checks and one-shot owned-child sequencing; no fixture launches."""

import hashlib
import os
import plistlib
import signal
import struct
import subprocess
import termios
import time
import tty
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from jeff.application.execution.native_pty import (
    NativePtyArtifact,
    NativePtyLaunchContext,
    NativePtyManifest,
)
from jeff.application.execution.pty_session import (
    NativeTerminalGrant,
    PtyInput,
    PtyRequest,
    PtySession,
)
from jeff.application.execution.pty_terminal import TerminalEnd, TerminalOutput
from jeff.infrastructure.runtime_execution import native_pty_artifact as artifacts
from jeff.infrastructure.runtime_execution import native_pty_child as native
from jeff.infrastructure.runtime_execution.pty_worker_session import PtyWorkerSession


@pytest.mark.parametrize("fault", [None, "changed", "extra_entitlement", "cdhash"])
def test_verified_artifact_checks_exact_bytes_signature_and_entitlements(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str | None,
) -> None:
    bundle = tmp_path / "Fixture.app"
    binary = bundle / "Contents/MacOS/jeff-pty"
    binary.parent.mkdir(parents=True)
    info = bundle / "Contents/Info.plist"
    data = struct.pack("<8I", 0xFEEDFACF, 0x0100000C, 0, 2, 0, 0, 0, 0)
    metadata = plistlib.dumps(
        {
            "CFBundleIdentifier": "dev.jeff.native-pty-fixture",
            "CFBundleExecutable": "jeff-pty",
            "CFBundlePackageType": "APPL",
        }
    )
    binary.write_bytes(data + (b"x" if fault == "changed" else b""))
    binary.chmod(0o500)
    info.write_bytes(metadata)
    pin = NativePtyArtifact(
        executable_sha256=hashlib.sha256(data).hexdigest(),
        info_sha256=hashlib.sha256(metadata).hexdigest(),
        code_directory_hash="c" * 40,
    )
    monkeypatch.setattr(artifacts, "_safe_directories", lambda _path: None)
    calls: list[tuple[str, ...]] = []

    def codesign(args: tuple[str, ...], *, deadline: float) -> tuple[bytes, bytes]:
        calls.append(args)
        if args[0] == "--verify":
            return b"", b""
        if args[1] == "--verbose=4":
            digest = b"d" * 40 if fault == "cdhash" else b"c" * 40
            return b"", b"Identifier=dev.jeff.native-pty-fixture\nCDHash=" + digest + b"\n"
        values = {"com.apple.security.app-sandbox": True}
        if fault == "extra_entitlement":
            values["com.apple.security.network.client"] = True
        return plistlib.dumps(values), b""

    monkeypatch.setattr(artifacts, "_codesign", codesign)
    if fault is None:
        assert artifacts.verify_native_bundle(bundle, pin, deadline=time.monotonic() + 1) == binary
        assert calls[0] == ("--verify", "--strict", str(bundle))
        assert calls[-1] == ("-d", "--entitlements", ":-", str(binary))
    else:
        with pytest.raises(artifacts.NativePtyFault):
            artifacts.verify_native_bundle(bundle, pin, deadline=time.monotonic() + 1)
        if fault == "changed":
            assert not calls


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "launch_ack",
        "workspace_changed",
        "birth_ack",
        "stop_ack",
        "signal_ack",
        "terminal_ack",
    ],
)
def test_only_original_child_can_be_cancelled_after_durable_intent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str | None,
) -> None:
    workspace = tmp_path / "work"
    workspace.mkdir(mode=0o700)
    bundle = tmp_path / "Fixture.app"
    binary = bundle / "Contents/MacOS/jeff-pty"
    pin = NativePtyArtifact(
        executable_sha256="a" * 64, info_sha256="b" * 64, code_directory_hash="c" * 40
    )
    manifest = NativePtyManifest(
        project_id=uuid4(),
        canonical_root=tmp_path / "project",
        session_id=uuid4(),
        artifact=pin,
        launch_context=NativePtyLaunchContext.for_workspace(workspace),
    )
    job, claim = uuid4(), uuid4()
    trace = []
    ended = False
    deadline = time.monotonic() + 5

    def journal(stage: str, observed_job: UUID, observed_claim: UUID, end: float) -> None:
        assert (observed_job, observed_claim, end) == (job, claim, deadline)
        trace.append(stage)
        if fault == stage + "_ack":
            raise OSError("synthetic lost acknowledgement")

    class Journal:
        def launch_intent(
            self,
            job: UUID,
            claim: UUID,
            reviewed: NativePtyManifest,
            *,
            deadline: float,
        ) -> None:
            assert reviewed == manifest
            journal("launch", job, claim, deadline)
            if fault == "workspace_changed":
                workspace.rename(tmp_path / "original-work")
                workspace.mkdir(mode=0o700)

        def child_started(self, job: UUID, claim: UUID, pid: int, *, deadline: float) -> None:
            assert pid == 41
            journal("birth", job, claim, deadline)

        def stop_intent(self, job: UUID, claim: UUID, *, deadline: float) -> None:
            journal("stop", job, claim, deadline)

        def cancelled(self, job: UUID, claim: UUID, *, deadline: float) -> None:
            journal("terminal", job, claim, deadline)

        def exited(self, job: UUID, claim: UUID, code: int, *, deadline: float) -> None:
            pytest.fail("The cancel path must not record normal exit.")

    class Child:
        pid = 41

        def poll(self) -> int | None:
            return -signal.SIGTERM if ended else None

        def send_signal(self, signum: int) -> None:
            nonlocal ended
            assert signum == signal.SIGTERM and not ended
            trace.append("signal")
            ended = True
            if fault == "signal_ack":
                raise OSError("synthetic signal failure")

        def wait(self, *, timeout: float) -> int:
            assert ended and timeout > 0
            return -signal.SIGTERM

    def spawn(argv: tuple[str, ...], **args: object) -> Child:
        assert argv == (str(binary),) and args["cwd"] == workspace and args["close_fds"]
        assert args["start_new_session"] and args["stdin"] == args["stdout"] == 402
        assert args["env"] == {"HOME": str(workspace), "PATH": "/usr/bin:/bin", "LC_ALL": "C"}
        trace.append("spawn")
        return Child()

    monkeypatch.setattr(native, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(os, "uname", lambda: SimpleNamespace(machine="arm64"))
    monkeypatch.setattr(native, "_safe_directories", lambda _path: None)

    def verify(*_args: object, **_kwargs: object) -> Path:
        trace.append("verify")
        return binary

    monkeypatch.setattr(native, "verify_native_bundle", verify)
    monkeypatch.setattr(os, "openpty", lambda: (401, 402))
    close = os.close
    monkeypatch.setattr(
        os,
        "close",
        lambda fd: trace.append(f"close:{fd}") if fd in (401, 402) else close(fd),
    )
    monkeypatch.setattr(os, "set_blocking", lambda *_a: None)
    monkeypatch.setattr(tty, "setraw", lambda _fd: None)
    monkeypatch.setattr(termios, "tcsetwinsize", lambda *_a: None)
    monkeypatch.setattr(subprocess, "Popen", spawn)
    child = native.NativePtyChild(bundle, pin, workspace, Journal())
    if fault in ("launch_ack", "birth_ack"):
        with pytest.raises(OSError):
            child.start(manifest, job, claim, deadline=deadline)
    elif fault == "workspace_changed":
        with pytest.raises(artifacts.NativePtyFault, match="workspace changed before dispatch"):
            child.start(manifest, job, claim, deadline=deadline)
    else:
        child.start(manifest, job, claim, deadline=deadline)
    with pytest.raises(artifacts.NativePtyFault):
        child.start(manifest, job, claim, deadline=deadline)
    assert child.cancel(deadline=deadline).outcome == ("cancelled" if fault is None else "unknown")
    assert child.cancel(deadline=deadline).outcome == "unknown"
    first = ["verify", "launch"]
    launched = first + ["verify", "spawn", "birth", "close:402"]
    assert trace == {
        "launch_ack": first,
        "workspace_changed": first + ["verify"],
        "birth_ack": launched,
        "stop_ack": launched + ["stop"],
        "signal_ack": launched + ["stop", "signal"],
    }.get(fault or "", launched + ["stop", "signal", "close:401", "terminal"])


def test_native_original_master_joins_shared_worker_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "work"
    workspace.mkdir(mode=0o700)
    pin = NativePtyArtifact(
        executable_sha256="a" * 64, info_sha256="b" * 64, code_directory_hash="c" * 40
    )
    manifest = NativePtyManifest(
        project_id=uuid4(),
        canonical_root=tmp_path / "project",
        session_id=uuid4(),
        artifact=pin,
        launch_context=NativePtyLaunchContext.for_workspace(workspace),
    )
    job, claim, owner = uuid4(), uuid4(), uuid4()
    trace = []
    journal = SimpleNamespace(
        launch_intent=lambda *_a, **_k: trace.append("intent"),
        child_started=lambda *_a, **_k: trace.append("started"),
        exited=lambda *args, **_k: trace.append(args),
    )
    slave: int | None = None

    def spawn(_argv: tuple[str, ...], **settings: object) -> SimpleNamespace:
        nonlocal slave
        stdin = settings["stdin"]
        assert isinstance(stdin, int)
        slave = os.dup(stdin)
        os.write(slave, b"native fixture ready\n")
        return SimpleNamespace(pid=41, wait=lambda *, timeout: 0)

    monkeypatch.setattr(native, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(os, "uname", lambda: SimpleNamespace(machine="arm64"))
    monkeypatch.setattr(native, "_safe_directories", lambda _path: None)
    monkeypatch.setattr(native, "verify_native_bundle", lambda *_a, **_kw: tmp_path / "jeff-pty")
    monkeypatch.setattr(subprocess, "Popen", spawn)
    child = native.NativePtyChild(tmp_path / "Fixture.app", pin, workspace, journal)
    deadline = time.monotonic() + 2

    def clock() -> int:
        return time.monotonic_ns() // 1_000_000

    grant = NativeTerminalGrant(manifest_digest=manifest.digest)
    session = PtySession(
        session_id=manifest.session_id, owner_instance_id=owner, job_id=job, grant=grant
    )
    session = session.admit(grant.digest, owner=owner, job=job, now_ms=clock())
    try:
        child.start(manifest, job, claim, deadline=deadline)
        assert slave is not None
        end = int(deadline * 1000)
        worker = PtyWorkerSession.open(
            session, child.terminal_lane(manifest.session_id), clock_ms=clock, deadline_ms=end
        )
        assert worker.receive(deadline_ms=end) == TerminalOutput("native fixture ready\n")
        request = PtyRequest(
            session_id=manifest.session_id, sequence=1, action=PtyInput(data=b"quit\n")
        )
        assert worker.submit(request, deadline_ms=end) == "accepted"
        assert os.read(slave, 16) == b"quit\n"
        os.write(slave, b"bye\n")
        assert worker.receive(deadline_ms=end) == TerminalOutput("bye\n")
        os.close(slave)
        slave = None
        assert worker.receive(deadline_ms=end) == TerminalEnd("exited", 0)
        assert trace == ["intent", "started", (job, claim, 0)]
    finally:
        if slave is not None:
            os.close(slave)
        if child._master is not None:
            os.close(child._master)
