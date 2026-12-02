"""Exercise the operator check with fake input and registration, never Cocoa or audio.

The proof path, one-time permission gate, and independent arm action are
checked without inspecting the real proof installation.
"""

from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock

import pytest

from jeff.application.voice_capture import CaptureEvent
from jeff.application.voice_shortcut import HotkeyUnavailable
from jeff.infrastructure.mac_audio import MicrophonePermission
from scripts import m07_mic_check
from scripts.m07_desktop_proof import _proof_paths
from scripts.m07_mic_check import MicCheck, PermissionGate, PermissionObservation


def test_desktop_proof_requires_explicit_private_shared_fixture(tmp_path: Path) -> None:
    data, runtime = (tmp_path.resolve() / name for name in ("data", "runtime"))
    data.mkdir(mode=0o700)
    runtime.mkdir(mode=0o700)
    marker = data / "postgresql.json"
    marker.write_text('{"database":"jeff"}')
    marker.chmod(0o600)
    with pytest.raises(ValueError, match="Pass both"):
        _proof_paths([])
    with pytest.raises(ValueError, match="only attaches"):
        _proof_paths([str(data), str(runtime)])
    marker.write_text('{"database":"jeff_cli_proof_testing"}')
    assert _proof_paths([str(data), str(runtime)]) == (data, runtime)
    alias = tmp_path / "runtime-alias"
    alias.symlink_to(runtime)
    with pytest.raises(ValueError, match="canonical"):
        _proof_paths([str(data), str(alias)])


def test_active_permission_observation_reports_changes_only() -> None:
    messages: list[str] = []
    read = Mock(side_effect=[3, 3, 0, 2, 2])
    observer = PermissionObservation(read, messages.append)
    assert [observer.read() for _ in range(5)] == [3, 3, 0, 2, 2]
    assert messages == [
        "Active probe microphone permission: authorized.",
        "Active probe microphone permission: not_determined.",
        "Active probe microphone permission: denied.",
    ]


def test_fresh_permission_entrypoint_does_not_request_or_inspect_input(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(m07_mic_check.sys, "platform", "darwin")
    monkeypatch.setattr(m07_mic_check.sys, "argv", ["mic-check", "--permission-status"])
    request = Mock(side_effect=AssertionError("observer must never request access"))
    monkeypatch.setattr(m07_mic_check, "_bundle_request", lambda: request)
    monkeypatch.setattr(m07_mic_check, "microphone_permission", lambda: MicrophonePermission.DENIED)
    inspect = Mock(side_effect=AssertionError("observer must never inspect a device"))
    monkeypatch.setattr(m07_mic_check, "_PinnedInspection", inspect)
    assert m07_mic_check.main() == 1
    assert m07_mic_check.main(bundled=True) == 0
    assert "Fresh process microphone permission: denied." in capsys.readouterr().out
    request.assert_not_called()
    inspect.assert_not_called()


def test_probe_permission_is_explicit_one_shot_and_does_not_arm_capture() -> None:
    rig = Rig()
    calls: list[str] = []

    def request() -> bool:
        calls.append("requested")
        return True

    gate = PermissionGate(request)
    assert gate.can_request(MicrophonePermission.NOT_DETERMINED)
    assert calls == []
    assert not gate.request(MicrophonePermission.DENIED)
    assert gate.request(MicrophonePermission.NOT_DETERMINED)
    assert not gate.request(MicrophonePermission.NOT_DETERMINED)
    assert not gate.can_request(MicrophonePermission.AUTHORIZED)
    assert calls == ["requested"]
    assert rig.registered == rig.capture.press_calls == 0


def test_plain_python_has_no_permission_request_route() -> None:
    gate = PermissionGate(None)
    assert not gate.can_request(MicrophonePermission.NOT_DETERMINED)
    assert not gate.request(MicrophonePermission.NOT_DETERMINED)


class FakeCapture:
    capture_may_be_open = False
    deadline: float | None = None
    press_calls = shutdown_calls = 0
    close_failed = False
    open_failed = False
    on_poll: Callable[[], None] | None = None

    def press(self) -> CaptureEvent:
        self.press_calls += 1
        if self.open_failed:
            return CaptureEvent.OPEN_FAILED
        self.deadline = 5.0
        self.capture_may_be_open = True
        return CaptureEvent.OPENED

    def release(self) -> CaptureEvent:
        if self.close_failed:
            return CaptureEvent.CLOSE_UNCONFIRMED
        self.capture_may_be_open = False
        self.deadline = None
        return CaptureEvent.RELEASED

    def poll(self) -> CaptureEvent | None:
        if self.on_poll is not None:
            self.on_poll()
        return None

    def shutdown(self) -> CaptureEvent | None:
        self.shutdown_calls += 1
        if self.close_failed:
            return CaptureEvent.CLOSE_UNCONFIRMED
        if not self.capture_may_be_open:
            return None
        self.capture_may_be_open = False
        self.deadline = None
        return CaptureEvent.SHUTDOWN


class Rig:
    def __init__(self) -> None:
        self.now = self.wall = 0.0
        self.registered = self.closed = 0
        self.messages: list[str] = []
        self.capture = FakeCapture()
        self.check = MicCheck(
            self.capture, self.messages.append, lambda: self.now, lambda: self.wall
        )

    def register(self) -> "Rig":
        self.registered += 1
        return self

    def close(self) -> None:
        self.closed += 1


def test_open_failure_reports_safe_stage_and_does_not_claim_capture() -> None:
    rig = Rig()
    rig.capture.open_failed = True
    check = MicCheck(
        rig.capture,
        rig.messages.append,
        lambda: rig.now,
        lambda: rig.wall,
        open_failure=lambda: "start input queue — Start input queue (OSStatus -50)",
    )
    check.start(rig.register)
    check.edge(True)
    assert "Capture startup stage: start input queue — Start input queue (OSStatus -50)." in (
        rig.messages
    )
    assert not rig.capture.capture_may_be_open


def test_no_capture_before_arming_and_stop_is_permanent() -> None:
    rig = Rig()
    rig.check.edge(True)
    assert rig.capture.press_calls == 0
    rig.check.start(rig.register)
    assert rig.registered == 1 and rig.capture.press_calls == 0
    rig.check.edge(True)
    assert rig.capture.capture_may_be_open
    rig.check.stop("window closed")
    assert not rig.capture.capture_may_be_open
    assert rig.capture.shutdown_calls == rig.closed == 1
    assert any("shutdown" in message and "disposed" in message for message in rig.messages)
    rig.check.edge(True)
    rig.check.start(rig.register)
    assert rig.registered == rig.capture.press_calls == rig.closed == 1


def test_release_reports_elapsed_and_activity_is_not_called_recognition() -> None:
    rig = Rig()
    rig.check.start(rig.register)
    rig.check.edge(True)
    rig.now = rig.wall = 1.25
    rig.capture.on_poll = lambda: setattr(rig.capture, "deadline", 30.0)
    rig.check.poll()
    rig.check.poll()
    assert sum("background noise" in message for message in rig.messages) == 1
    rig.check.edge(False)
    assert "released at 1.25s from press: owned queue disposed; capture OFF." in rig.messages


def test_session_limit_closes_capture_and_ignores_new_edges() -> None:
    rig = Rig()
    rig.check.start(rig.register)
    for age in range(1, 120):
        rig.now = rig.wall = float(age)
        rig.check.poll()
    rig.check.edge(True)
    rig.now = rig.wall = 120.0
    rig.check.edge(True)
    assert rig.check.ended and rig.check.cleanup_ok
    assert rig.capture.press_calls == rig.capture.shutdown_calls == rig.closed == 1
    assert not rig.capture.capture_may_be_open
    assert "session limit" in rig.messages[-1]


def test_wall_gap_closes_even_if_monotonic_did_not_move() -> None:
    rig = Rig()
    rig.check.start(rig.register)
    rig.check.edge(True)
    rig.wall = 8.0
    rig.check.poll()
    assert rig.check.ended and rig.closed == 1
    assert "event loop gap" in rig.messages[-1]


def test_unconfirmed_closure_reports_failure_and_disarms() -> None:
    rig = Rig()
    rig.check.start(rig.register)
    rig.check.edge(True)
    rig.capture.close_failed = True
    rig.check.edge(False)
    assert rig.check.ended and not rig.check.cleanup_ok
    assert rig.closed == 1
    assert not any("capture OFF" in message for message in rig.messages)


def test_timed_stop_waits_for_running_poll_and_does_not_reopen() -> None:
    rig = Rig()
    rig.check.start(rig.register, timed_stop=True)
    rig.check.poll()
    assert rig.capture.press_calls == 0
    rig.check.edge(True)
    rig.now = rig.wall = 0.25
    rig.check.poll()
    assert "Timed stop in two seconds" in rig.messages[-1]
    rig.now = rig.wall = 2.24
    rig.check.poll()
    assert not rig.check.ended and rig.capture.capture_may_be_open
    rig.now = rig.wall = 2.25
    rig.check.poll()
    assert rig.check.ended and rig.check.timed_stop_verified
    assert not rig.capture.capture_may_be_open
    assert rig.closed == rig.capture.shutdown_calls == 1
    rig.check.edge(True)
    rig.check.edge(False)
    rig.check.edge(True)
    assert rig.capture.press_calls == 1


def test_releasing_early_is_not_a_timed_stop_pass() -> None:
    rig = Rig()
    rig.check.start(rig.register, timed_stop=True)
    rig.check.edge(True)
    rig.check.poll()
    rig.check.edge(False)
    assert rig.check.ended and not rig.check.timed_stop_verified
    assert rig.check.cleanup_ok and rig.closed == 1
    assert "Timed stop not verified." in rig.messages


def test_cleanup_failure_cannot_pass_timed_stop() -> None:
    rig = Rig()
    rig.check.start(rig.register, timed_stop=True)
    rig.check.edge(True)
    rig.check.poll()
    rig.capture.close_failed = True
    rig.now = rig.wall = 2.0
    rig.check.poll()
    assert rig.check.ended and not rig.check.cleanup_ok and not rig.check.timed_stop_verified
    assert not any("capture OFF" in message for message in rig.messages)


def test_registration_conflict_has_no_capture_or_fallback() -> None:
    rig = Rig()

    def unavailable() -> Rig:
        raise HotkeyUnavailable("Shortcut unavailable")

    rig.check.start(unavailable)
    rig.check.edge(True)
    rig.check.start(rig.register)
    assert rig.check.ended and rig.registered == 0 and rig.capture.press_calls == 0
    assert "Shortcut unavailable" in rig.messages
