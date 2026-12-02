"""Operator-only, capture-only Phase 1C probe. Run from the source root with -m.

Queue readback describes the stream owned by Jeff, not the state of the system
microphone for other applications. Permission and arming are separate actions.
"""

import ctypes as c
import sys
from collections.abc import Callable
from time import monotonic, time
from typing import Protocol

from jeff.application.voice_capture import CaptureEvent
from jeff.application.voice_shortcut import DEFAULT_SHORTCUT, HotkeyUnavailable
from jeff.infrastructure.mac_audio import (
    DefaultInputStatus,
    MicrophonePermission,
    _MacAudioInspection,
    diagnose_microphone,
    microphone_permission,
)
from jeff.infrastructure.mac_audio_capture import (
    CaptureUnavailable,
    InputDevice,
    MicrophoneCapture,
    _AudioQueue,
    _Buffer,
)
from jeff.infrastructure.mac_hotkey import MacHotkey
from scripts.m07_silero_probe import SUPPORTED_RATES, BufferedSpeechActivity, load_silero

SESSION_SECONDS = 120.0
MAX_POLL_GAP_SECONDS = 2.0
TIMED_STOP_SECONDS = 2.0
_TIMED_STOP_REASON = "timed stop while held"


class Capture(Protocol):
    """Expose capture ownership and deadlines to the operator probe."""

    @property
    def capture_may_be_open(self) -> bool: ...

    @property
    def deadline(self) -> float | None: ...

    def press(self) -> CaptureEvent | None: ...

    def release(self) -> CaptureEvent | None: ...

    def poll(self) -> CaptureEvent | None: ...

    def shutdown(self) -> CaptureEvent | None: ...


class Registration(Protocol):
    """Close the single temporary shortcut registration owned by the probe."""

    def close(self) -> None: ...


class MicCheck:
    """One nonrenewable session. All calls run on the operator window's event loop."""

    def __init__(
        self,
        capture: Capture,
        report: Callable[[str], None],
        clock: Callable[[], float] = monotonic,
        wall: Callable[[], float] = time,
        open_failure: Callable[[], str | None] = lambda: None,
        speech_detector: bool = False,
    ) -> None:
        self._capture = capture
        self._open_failure = open_failure
        self._speech_detector = speech_detector
        self._report = report
        self._clock, self._wall = clock, wall
        self._started: float | None = None
        self._ended = False
        self._last_poll = self._last_wall = 0.0
        self._pressed_at: float | None = None
        self._activity_reported = False
        self._timed_stop = False
        self._stop_at: float | None = None
        self.timed_stop_verified = False
        self._registration: Registration | None = None
        self.cleanup_ok = True

    @property
    def ended(self) -> bool:
        return self._ended

    def start(self, register: Callable[[], Registration], *, timed_stop: bool = False) -> None:
        if self._started is not None or self._ended:
            return
        self._timed_stop = timed_stop
        self._started = self._last_poll = self._clock()
        self._last_wall = self._wall()
        try:
            self._registration = register()
        except HotkeyUnavailable as error:
            self._report(str(error))
            self.stop("registration failed")
            return
        self._report("Armed for up to 120 seconds. Hold Control+Shift+Space to capture.")
        if timed_stop:
            self._report("Timed stop selected. Keep holding until the probe ends the check.")

    def _expired(self) -> str | None:
        now, wall = self._clock(), self._wall()
        if self._started is not None and now - self._started >= SESSION_SECONDS:
            return "session limit"
        if not 0 <= now - self._last_poll <= MAX_POLL_GAP_SECONDS or not (
            0 <= wall - self._last_wall <= MAX_POLL_GAP_SECONDS
        ):
            return "event loop gap or system clock change"
        self._last_poll, self._last_wall = now, wall
        return None

    def edge(self, pressed: bool) -> None:
        if self._ended or self._registration is None:
            return
        if (reason := self._expired()) is not None:
            self.stop(reason)
            return
        if pressed:
            before_press = self._clock()
            event = self._capture.press()
            if event is CaptureEvent.OPENED:
                self._pressed_at = before_press
                self._activity_reported = False
        else:
            was_capturing = self._pressed_at is not None
            event = self._capture.release()
            self._observe(event)
            if was_capturing and self._timed_stop and not self._ended:
                self.stop("shortcut released before timed stop")
            return
        self._observe(event)

    def poll(self) -> None:
        if self._ended or self._registration is None:
            return
        if (reason := self._expired()) is not None:
            self.stop(reason)
            return
        before = self._capture.deadline
        event = self._capture.poll()
        self._observe(event)
        if self._timed_stop and not self._ended:
            if event is not None:
                self.stop("capture ended before timed stop")
                return
            if self._pressed_at is not None and self._capture.capture_may_be_open:
                now = self._clock()
                if self._stop_at is None:
                    self._stop_at = now + TIMED_STOP_SECONDS
                    self._report("Timed stop in two seconds. Keep holding the shortcut.")
                elif now >= self._stop_at:
                    self.stop(_TIMED_STOP_REASON)
                    return
        after = self._capture.deadline
        if (
            before is not None
            and after is not None
            and after > before
            and not self._activity_reported
        ):
            self._activity_reported = True
            self._report(
                "Silero detected speech. The 30-second hard limit still applies."
                if self._speech_detector
                else "Activity gate triggered; this may be speech or background noise."
            )

    def _observe(self, event: CaptureEvent | None) -> None:
        if event is None:
            return
        if event is CaptureEvent.OPENED:
            self._report("Queue start returned; waiting for running-state readback.")
        elif event is CaptureEvent.CLOSE_UNCONFIRMED:
            self.cleanup_ok = False
            self._report("Capture closure unconfirmed. Stop the check; do not count this as OFF.")
            self.stop("unconfirmed closure")
        elif event is CaptureEvent.OPEN_FAILED:
            if (detail := self._open_failure()) is not None:
                self._report(f"Capture startup stage: {detail}.")
            self._report("Capture opening failed; no owned queue remains. Release before retrying.")
        else:
            elapsed = ""
            if self._pressed_at is not None:
                elapsed = f" at {self._clock() - self._pressed_at:.2f}s from press"
            self._pressed_at = None
            self._report(f"{event.value}{elapsed}: owned queue disposed; capture OFF.")

    def stop(self, reason: str) -> None:
        if self._ended:
            return
        self._ended = True
        event = None
        try:
            event = self._capture.shutdown()
        except Exception:
            self.cleanup_ok = False
            self._report("Shutdown raised unexpectedly; capture closure unconfirmed.")
        else:
            self._observe(event)
        registration, self._registration = self._registration, None
        if registration is not None:
            try:
                registration.close()
            except HotkeyUnavailable as error:
                self.cleanup_ok = False
                self._report(str(error))
        if self._capture.capture_may_be_open:
            self.cleanup_ok = False
        if self._timed_stop:
            self.timed_stop_verified = (
                reason == _TIMED_STOP_REASON and event is CaptureEvent.SHUTDOWN and self.cleanup_ok
            )
            self._report(
                "Timed stop passed: owned queue disposed and shortcut unregistered."
                if self.timed_stop_verified
                else "Timed stop not verified."
            )
        self._report(f"Check ended ({reason}). No further capture in this session.")


class PermissionGate:
    """A single operator request is allowed; permission never arms the check."""

    def __init__(self, request: Callable[[], bool] | None) -> None:
        self._request = request
        self.requested = False

    def can_request(self, permission: MicrophonePermission) -> bool:
        return (
            self._request is not None
            and not self.requested
            and permission is MicrophonePermission.NOT_DETERMINED
        )

    def request(self, permission: MicrophonePermission) -> bool:
        if not self.can_request(permission) or self._request is None:
            return False
        self.requested = True
        return self._request()


def _bundle_request() -> Callable[[], bool]:
    request = c.CDLL(None).JeffMicProbeRequest
    request.argtypes, request.restype = [], c.c_int
    return lambda: request() == 1


class PermissionObservation:
    """Report changes in the active probe’s own readback, never grant or revoke access."""

    def __init__(self, read: Callable[[], int], report: Callable[[str], None]) -> None:
        self._read, self._report = read, report
        self._previous: int | None = None

    def read(self) -> int:
        status = self._read()
        if status != self._previous:
            self._previous = status
            permission = microphone_permission(lambda: status)
            self._report(f"Active probe microphone permission: {permission.value}.")
        return status


class _PinnedInspection(_MacAudioInspection):
    """Refuse another physical device, even between diagnostic holds."""

    def __init__(self) -> None:
        self._id = super().default_input_id()
        self._uid = super().input_uid(self._id) if self._id else None
        self._permission_observation: PermissionObservation | None = None

    def observe_permission(self, report: Callable[[str], None]) -> None:
        self._permission_observation = PermissionObservation(super().permission_status, report)

    def permission_status(self) -> int:
        observation = self._permission_observation
        return observation.read() if observation is not None else super().permission_status()

    def default_input_id(self) -> int:
        current = super().default_input_id()
        if current != self._id or not current or super().input_uid(current) != self._uid:
            return 0
        return current


class _ObservedQueue(_AudioQueue):
    def __init__(
        self, report: Callable[[str], None], activity: BufferedSpeechActivity | None = None
    ) -> None:
        self._activity = activity
        super().__init__()
        self._report = report
        self._reported_running = False

    def prepare(self, device: InputDevice) -> None:
        super().prepare(device)
        if self._activity is not None:
            self._activity.reset()
            if self.nominal_sample_rate not in SUPPORTED_RATES:
                self._report(f"Silero cannot use this input rate: {self.nominal_sample_rate:g} Hz.")
                raise CaptureUnavailable("Unsupported Silero proof input rate")
            self._report(f"Silero input rate: {self.nominal_sample_rate:g} Hz.")

    def _consume(
        self, context: int, queue: int, buffer: int, timestamp: int, count: int, packets: int
    ) -> None:
        if self._activity is not None:
            with self._lock:
                if self._accepting:
                    packet = c.cast(buffer, c.POINTER(_Buffer)).contents
                    if not packet.data or packet.size > min(packet.capacity, 4096):
                        self._activity.push(b"", 0)
                    else:
                        self._activity.push(c.string_at(packet.data, packet.size), self._rate)
        super()._consume(context, queue, buffer, timestamp, count, packets)

    def close(self) -> None:
        try:
            super().close()
        finally:
            if self._activity is not None:
                self._activity.reset()

    def level_db(self) -> float:
        level = super().level_db()
        if not self._reported_running:
            self._reported_running = True
            self._report("Owned Audio Queue readback: running.")
        return level


def _permission_status_only(bundled: bool) -> int:
    if not bundled:
        print("The permission observer must run inside the Mic Check bundle.", file=sys.stderr)
        return 1
    try:
        _bundle_request()  # Resolve the launcher's identity-specific symbol without invoking it.
    except (OSError, AttributeError):
        print("The Mic Check bundle launcher is not available.", file=sys.stderr)
        return 1
    status = microphone_permission()
    print(f"Fresh process microphone permission: {status.value}.")
    return int(status is MicrophonePermission.UNAVAILABLE)


def main(*, bundled: bool = False) -> int:
    """Open the operator probe, or perform the explicit permission readback only."""
    if sys.platform != "darwin":
        print("This operator check requires native macOS.", file=sys.stderr)
        return 1
    if sys.argv[1:] == ["--permission-status"]:
        return _permission_status_only(bundled)
    from PySide6 import QtCore, QtWidgets  # type: ignore[import-not-found,unused-ignore]

    app = QtWidgets.QApplication(["M07 microphone check"])
    if app.platformName() != "cocoa":
        print("This operator check requires the native Cocoa desktop.", file=sys.stderr)
        return 1
    try:
        inspection = _PinnedInspection()
    except (OSError, UnicodeError):
        print("Could not resolve the current system microphone; no capture attempted.")
        return 1
    diagnosis = diagnose_microphone(inspection)
    if not bundled and diagnosis.permission is not MicrophonePermission.AUTHORIZED:
        print(f"Microphone permission: {diagnosis.permission.value}. No capture attempted.")
        return 1
    try:
        gate = PermissionGate(_bundle_request() if bundled else None)
    except (OSError, AttributeError):
        print("Missing dedicated permission launcher. No capture attempted.")
        return 1
    if diagnosis.input_status is not DefaultInputStatus.AVAILABLE:
        print(f"System Default microphone: {diagnosis.input_status.value}. No capture attempted.")
        return 1

    window = QtWidgets.QWidget()
    window.setWindowTitle("Jeff — M07 microphone check")
    layout = QtWidgets.QVBoxLayout(window)
    device = QtWidgets.QLabel()
    device.setTextFormat(QtCore.Qt.TextFormat.PlainText)
    layout.addWidget(device)
    layout.addWidget(QtWidgets.QLabel("Start only if this is the MacBook’s built-in microphone."))
    output = QtWidgets.QPlainTextEdit()
    output.setReadOnly(True)
    layout.addWidget(output)
    request = QtWidgets.QPushButton("Request microphone access")
    layout.addWidget(request)
    timed = QtWidgets.QCheckBox("Stop two seconds after capture is confirmed running")
    layout.addWidget(timed)
    silero = QtWidgets.QCheckBox("Use local Silero speech detector (16, 24, or 48 kHz)")
    layout.addWidget(silero)
    start = QtWidgets.QPushButton("Arm one microphone check")
    stop = QtWidgets.QPushButton("Stop check")
    layout.addWidget(start)
    layout.addWidget(stop)

    def report(message: str) -> None:
        output.appendPlainText(message)
        try:
            print(message, flush=True)
        except OSError:
            pass  # The operator can still read the in-window report.

    inspection.observe_permission(report)

    def new_check(activity: BufferedSpeechActivity | None = None) -> MicCheck:
        capture = MicrophoneCapture(
            inspection,
            lambda: _ObservedQueue(report, activity),
            speech_activity=activity.poll if activity else None,
        )
        return MicCheck(
            capture,
            report,
            open_failure=lambda: capture.open_failure,
            speech_detector=activity is not None,
        )

    check = new_check()
    timer = QtCore.QTimer(window)
    timer.setInterval(100)
    timer.setTimerType(QtCore.Qt.TimerType.PreciseTimer)

    permission_timer = QtCore.QTimer(window)
    permission_timer.setInterval(500)
    armed = False

    def refresh_permission() -> None:
        current = diagnose_microphone(inspection)
        permission = current.permission
        device.setText(
            f"System Default: {current.input_name or current.input_status.value}"
            f" · permission {permission.value}"
        )
        request.setVisible(gate.can_request(permission))
        start.setEnabled(
            not armed
            and not check.ended
            and permission is MicrophonePermission.AUTHORIZED
            and current.input_status is DefaultInputStatus.AVAILABLE
        )
        if permission is not MicrophonePermission.NOT_DETERMINED:
            permission_timer.stop()

    def request_permission() -> None:
        current = diagnose_microphone(inspection)
        if gate.request(current.permission):
            report("Permission requested. Allow only if macOS identifies Jeff M07 Mic Check.")
            permission_timer.start()
        else:
            report("Permission request refused; no capture attempted.")
        refresh_permission()

    def stop_check(reason: str) -> None:
        start.setEnabled(False)
        request.setEnabled(False)
        timed.setEnabled(False)
        silero.setEnabled(False)
        permission_timer.stop()
        timer.stop()
        check.stop(reason)

    def drive(action: Callable[[], None]) -> None:
        try:
            action()
        except Exception:
            check.cleanup_ok = False
            stop_check("unexpected diagnostic fault")
        finally:
            if check.ended:
                timer.stop()

    def register() -> Registration:
        # Defer delivery until Carbon has returned; cleanup may unregister the chord.
        return MacHotkey(
            DEFAULT_SHORTCUT,
            lambda pressed: QtCore.QTimer.singleShot(
                0, window, lambda: drive(lambda: check.edge(pressed))
            ),
        )

    def arm() -> None:
        nonlocal armed, check
        refresh_permission()
        if not start.isEnabled():
            return
        if silero.isChecked():
            try:
                check = new_check(load_silero())
            except OSError as error:
                report(str(error))
                stop_check("speech detector unavailable")
                return
            report("Local Silero loaded. Capture is still off.")
        silero.setEnabled(False)
        armed = True
        start.setEnabled(False)
        timed.setEnabled(False)
        drive(lambda: check.start(register, timed_stop=timed.isChecked()))
        if not check.ended:
            timer.start()

    def state_changed(state: QtCore.Qt.ApplicationState) -> None:
        if armed and state != QtCore.Qt.ApplicationState.ApplicationActive:
            stop_check("window lost application focus")

    timer.timeout.connect(lambda: drive(check.poll))
    permission_timer.timeout.connect(refresh_permission)
    request.clicked.connect(request_permission)
    start.clicked.connect(arm)
    stop.clicked.connect(lambda: stop_check("operator stop"))
    app.applicationStateChanged.connect(state_changed)
    app.aboutToQuit.connect(lambda: stop_check("window closed"))
    refresh_permission()
    window.show()
    try:
        result = int(app.exec())
    finally:
        stop_check("application exit")
    return result if check.cleanup_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
