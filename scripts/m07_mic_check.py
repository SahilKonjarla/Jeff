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
)
from jeff.infrastructure.mac_audio_capture import MicrophoneCapture, _AudioQueue
from jeff.infrastructure.mac_hotkey import MacHotkey

SESSION_SECONDS = 120.0
MAX_POLL_GAP_SECONDS = 2.0


class Capture(Protocol):
    @property
    def capture_may_be_open(self) -> bool: ...

    @property
    def deadline(self) -> float | None: ...

    def press(self) -> CaptureEvent | None: ...

    def release(self) -> CaptureEvent | None: ...

    def poll(self) -> CaptureEvent | None: ...

    def shutdown(self) -> CaptureEvent | None: ...


class Registration(Protocol):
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
    ) -> None:
        self._capture = capture
        self._open_failure = open_failure
        self._report = report
        self._clock, self._wall = clock, wall
        self._started: float | None = None
        self._ended = False
        self._last_poll = self._last_wall = 0.0
        self._pressed_at: float | None = None
        self._activity_reported = False
        self._registration: Registration | None = None
        self.cleanup_ok = True

    @property
    def ended(self) -> bool:
        return self._ended

    def start(self, register: Callable[[], Registration]) -> None:
        if self._started is not None or self._ended:
            return
        self._started = self._last_poll = self._clock()
        self._last_wall = self._wall()
        try:
            self._registration = register()
        except HotkeyUnavailable as error:
            self._report(str(error))
            self.stop("registration failed")
            return
        self._report("Armed for up to 120 seconds. Hold Control+Shift+Space to capture.")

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
            event = self._capture.release()
        self._observe(event)

    def poll(self) -> None:
        if self._ended or self._registration is None:
            return
        if (reason := self._expired()) is not None:
            self.stop(reason)
            return
        before = self._capture.deadline
        self._observe(self._capture.poll())
        after = self._capture.deadline
        if (
            before is not None
            and after is not None
            and after > before
            and not self._activity_reported
        ):
            self._activity_reported = True
            self._report("Activity gate triggered; this may be speech or background noise.")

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


class _PinnedInspection(_MacAudioInspection):
    """Refuse another physical device, even between diagnostic holds."""

    def __init__(self) -> None:
        self._id = super().default_input_id()
        self._uid = super().input_uid(self._id) if self._id else None

    def default_input_id(self) -> int:
        current = super().default_input_id()
        if current != self._id or not current or super().input_uid(current) != self._uid:
            return 0
        return current


class _ObservedQueue(_AudioQueue):
    def __init__(self, report: Callable[[str], None]) -> None:
        super().__init__()
        self._report = report
        self._reported_running = False

    def level_db(self) -> float:
        level = super().level_db()
        if not self._reported_running:
            self._reported_running = True
            self._report("Owned Audio Queue readback: running.")
        return level


def main(*, bundled: bool = False) -> int:
    if sys.platform != "darwin":
        print("This operator check requires native macOS.", file=sys.stderr)
        return 1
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

    capture = MicrophoneCapture(inspection, lambda: _ObservedQueue(report))
    check = MicCheck(capture, report, open_failure=lambda: capture.open_failure)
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
        nonlocal armed
        refresh_permission()
        if not start.isEnabled():
            return
        armed = True
        start.setEnabled(False)
        drive(lambda: check.start(register))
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
