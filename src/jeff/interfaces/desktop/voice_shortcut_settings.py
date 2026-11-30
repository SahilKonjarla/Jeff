"""Session-local shortcut settings and a bounded no-audio Cocoa test."""

from collections.abc import Callable
from time import monotonic, time
from typing import Protocol

from PySide6 import QtCore, QtWidgets  # type: ignore[import-not-found,unused-ignore]

from .mac_hotkey import HotkeyUnavailable, MacHotkey
from .voice_shortcut import DEFAULT_SHORTCUT, Shortcut, parse_shortcut

_TEST_SECONDS = 30.0
_RELEASE_SECONDS = 5.0
_MAX_EVENT_GAP = 2.0


class Registration(Protocol):
    def close(self) -> None: ...


def _register_on_cocoa(chord: Shortcut, edge: Callable[[bool], None]) -> Registration:
    if QtWidgets.QApplication.platformName() != "cocoa":
        raise HotkeyUnavailable("Shortcut testing needs a native macOS desktop session.")
    return MacHotkey(chord, edge)


class ShortcutSettings(QtWidgets.QGroupBox):  # type: ignore[misc,unused-ignore]
    """Register only while explicitly testing. There is no connection to microphone capture."""

    def __init__(
        self,
        current: Shortcut,
        select: Callable[[Shortcut], None],
        register: Callable[[Shortcut, Callable[[bool], None]], Registration] = _register_on_cocoa,
        clock: Callable[[], float] = monotonic,
        wall_clock: Callable[[], float] = time,
    ) -> None:
        super().__init__("Hold-to-talk shortcut — test never opens the microphone")
        self._current, self._select, self._register = current, select, register
        self._clock, self._wall_clock = clock, wall_clock
        self._registration: Registration | None = None
        self._check_id = 0
        self._deadline = self._last_poll = self._last_wall = 0.0
        self._held_since: float | None = None
        self._release_required = False
        self._ending = False
        self._removal_failed = False

        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(QtWidgets.QLabel("Use Space or a physical ANSI letter with modifiers."))
        self.input = QtWidgets.QLineEdit(current.label)
        self.input.setAccessibleName("Hold-to-talk shortcut")
        layout.addWidget(self.input)
        row = QtWidgets.QHBoxLayout()
        self.test = QtWidgets.QPushButton("Test shortcut")
        self.stop = QtWidgets.QPushButton("Stop test")
        self.stop.setEnabled(False)
        for label, handler in (
            ("Apply shortcut", self.apply_shortcut), ("Reset to default", self.reset_shortcut)
        ):
            button = QtWidgets.QPushButton(label)
            button.clicked.connect(handler)
            row.addWidget(button)
        self.test.clicked.connect(self.start_test)
        self.stop.clicked.connect(self.stop_test)
        row.addWidget(self.test)
        row.addWidget(self.stop)
        layout.addLayout(row)
        self.status = QtWidgets.QLabel(f"Selected for this session: {current.label}")
        self.status.setWordWrap(True)
        self.status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self.poll)
        app = QtWidgets.QApplication.instance()
        if isinstance(app, QtWidgets.QApplication):
            app.applicationStateChanged.connect(self._application_state_changed)
            app.aboutToQuit.connect(self.stop_test)

    def apply_shortcut(self) -> None:
        try:
            chord = parse_shortcut(self.input.text())
        except ValueError as error:
            if self._end_test():
                self.status.setText(str(error))
            return
        self._choose(chord)

    def reset_shortcut(self) -> None:
        self._choose(DEFAULT_SHORTCUT)

    def _choose(self, chord: Shortcut) -> None:
        if not self._end_test():
            return
        self._current = chord
        self._select(chord)
        self.input.setText(chord.label)
        self.status.setText(f"Selected for this session: {chord.label}")

    def start_test(self) -> None:
        if self._registration is not None or self._removal_failed:
            return
        if self.input.text() != self._current.label:
            self.status.setText("Apply the edited shortcut before testing.")
            return
        self._check_id += 1
        check_id = self._check_id
        try:
            self._registration = self._register(
                self._current, lambda pressed: self._edge(check_id, pressed)
            )
        except HotkeyUnavailable as error:
            self.status.setText(str(error))
            return
        self._last_poll = self._clock()
        self._last_wall = self._wall_clock()
        self._deadline = self._last_poll + _TEST_SECONDS
        self.test.setEnabled(False)
        self.stop.setEnabled(True)
        self.status.setText(f"Testing {self._current.label} for 30 seconds. Mic is off.")
        self._timer.start()

    def _edge(self, check_id: int, pressed: bool) -> None:
        if check_id != self._check_id or not self.poll():
            return
        if pressed:
            if self._held_since is None and not self._release_required:
                self._held_since = self._clock()
                self.status.setText("Press detected. Mic is off.")
        elif self._held_since is not None or self._release_required:
            self._held_since = None
            self._release_required = False
            self.status.setText("Release detected. Ready for a fresh press. Mic is off.")

    def poll(self) -> bool:
        registration = self._registration
        if registration is None or self._ending:
            return False
        now, wall = self._clock(), self._wall_clock()
        if (
            now >= self._deadline
            or now - self._last_poll > _MAX_EVENT_GAP
            or not 0 <= wall - self._last_wall <= _MAX_EVENT_GAP
        ):
            # Poll may run inside a Carbon callback. Stop accepting input now and defer removal.
            self._timer.stop()
            self._ending = True
            QtCore.QTimer.singleShot(0, self, lambda: self._stop_if_current(registration))
            return False
        self._last_poll, self._last_wall = now, wall
        if self._held_since is not None and now - self._held_since >= _RELEASE_SECONDS:
            self._held_since = None
            self._release_required = True
            self.status.setText("Release not seen. Release and press again. Mic is off.")
        return True

    def _stop_if_current(self, registration: Registration) -> None:
        if self._registration is registration:
            self.stop_test()

    def _application_state_changed(self, state: QtCore.Qt.ApplicationState) -> None:
        # Inactive is normal for global shortcuts; suspension terminates the test.
        if state == QtCore.Qt.ApplicationState.ApplicationSuspended:
            self.stop_test()

    def stop_test(self) -> None:
        if self._registration is not None and self._end_test():
            self.status.setText("Shortcut test ended. Mic is off.")

    def _end_test(self) -> bool:
        self._timer.stop()
        registration, self._registration = self._registration, None
        self._held_since = None
        self._release_required = False
        self._ending = False
        self.stop.setEnabled(False)
        if registration is not None:
            try:
                registration.close()
            except HotkeyUnavailable as error:
                self._removal_failed = True
                self.status.setText(str(error))
        self.test.setEnabled(not self._removal_failed)
        return not self._removal_failed
