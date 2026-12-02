"""Explicit desktop lifecycle controls; presentation state is not daemon authority."""

from collections.abc import Callable
from typing import Literal

from PySide6 import QtCore, QtWidgets  # type: ignore[import-not-found,unused-ignore]

from jeff.application.projects import Failure
from jeff.application.runtime import ControlFault, ControlSuccess, RuntimeControl, control_failure
from jeff.application.voice_shortcut import (
    DEFAULT_SHORTCUT,
    RegisterShortcut,
    Shortcut,
    unavailable_shortcut,
)

from .icons import jeff_icon
from .session import ProjectAnswer
from .voice_controls import MicrophoneActivity
from .voice_shortcut_settings import ShortcutSettings


def lifecycle_result(
    action: Literal["start", "stop"], call: Callable[[], ControlSuccess | Failure]
) -> ProjectAnswer:
    """Translate one lifecycle result without turning uncertainty into another attempt."""
    try:
        result = call()
    except ControlFault as error:
        result = control_failure(error.code)
    except OSError:
        return ProjectAnswer("Daemon outcome unconfirmed. Check status before retrying.", True)
    if isinstance(result, Failure):
        return ProjectAnswer(result.error.message, True)
    verb = "running" if action == "start" else "stopped"
    if result.data.state != verb:
        return ProjectAnswer("Daemon outcome unconfirmed. Check status before retrying.", True)
    return ProjectAnswer(f"Jeff daemon {verb}.", True)


class DesktopControls(QtCore.QObject):  # type: ignore[misc,unused-ignore]
    """Expose the same lifecycle actions in the window and the optional menu bar."""

    def __init__(
        self,
        window: QtWidgets.QWidget,
        tray: QtWidgets.QSystemTrayIcon,
        quiet: QtWidgets.QCheckBox,
        start_runtime: Callable[[str], ControlSuccess | Failure] | None,
        control: Callable[[], RuntimeControl],
        submit: Callable[[Callable[[], ProjectAnswer]], None],
        choose_project: Callable[[], None],
        before_settings: Callable[[], None] = lambda: None,
        voice_settings: Callable[[QtWidgets.QVBoxLayout], None] = lambda _: None,
        register_shortcut: RegisterShortcut = unavailable_shortcut,
    ) -> None:
        super().__init__(window)
        self.window, self.tray, self.quiet = window, tray, quiet
        self.start_runtime, self.control, self.submit = start_runtime, control, submit
        self.before_settings = before_settings
        self.voice_settings = voice_settings
        self.register_shortcut = register_shortcut
        self.allow_start = False
        self.allow_stop = False
        self.quitting = False
        self.shortcut = DEFAULT_SHORTCUT
        self.row = QtWidgets.QHBoxLayout()
        self.start_button = QtWidgets.QPushButton("Start Jeff…")
        self.stop_button = QtWidgets.QPushButton("Stop Jeff…")
        settings = QtWidgets.QPushButton("Settings…")
        for button, callback in (
            (self.start_button, self.start),
            (self.stop_button, self.stop),
            (settings, self.settings),
        ):
            self.row.addWidget(button)
            button.clicked.connect(callback)
        self.menu = None
        self.menu_start = self.menu_stop = self.menu_quiet = self.menu_mic = None
        if tray.isSystemTrayAvailable():
            self.menu = QtWidgets.QMenu(window)
            self.menu.addAction("Open Jeff console", self.open_console)
            self.menu_mic = self.menu.addAction("")
            self.menu_mic.setEnabled(False)
            self.update_microphone_activity(MicrophoneActivity.OFF)
            self.menu.addAction("Choose project…", lambda: self.switch_project(choose_project))
            self.menu_start = self.menu.addAction("Start Jeff…", self.start)
            self.menu_stop = self.menu.addAction("Stop Jeff…", self.stop)
            self.menu_quiet = self.menu.addAction("Quiet mode")
            self.menu_quiet.setCheckable(True)
            self.menu_quiet.setChecked(quiet.isChecked())
            self.menu_quiet.setEnabled(quiet.isEnabled())
            self.menu_quiet.toggled.connect(quiet.setChecked)
            quiet.toggled.connect(self.menu_quiet.setChecked)
            self.menu.addAction("Settings…", self.settings)
            self.menu.addSeparator()
            self.menu.addAction("Quit desktop (leave daemon running)", self.quit_desktop)
            tray.setContextMenu(self.menu)
            tray.show()
            window.installEventFilter(self)

    def update_microphone_activity(self, activity: MicrophoneActivity) -> None:
        """Mirror capture state without granting the menu any microphone controls."""
        if self.menu_mic is None:
            return
        label = f"Microphone: {activity.value}"
        self.menu_mic.setText(label)
        self.tray.setToolTip(f"Jeff · {label}")
        self.tray.setIcon(jeff_icon("tray" if activity is MicrophoneActivity.OFF else "tray-mic"))

    def sync(self, *, idle: bool, stopped: bool, running: bool) -> None:
        self.allow_start = idle and stopped and self.start_runtime is not None
        self.allow_stop = idle and running
        self.start_button.setEnabled(self.allow_start)
        self.stop_button.setEnabled(self.allow_stop)
        if self.menu_start is not None and self.menu_stop is not None:
            self.menu_start.setEnabled(self.allow_start)
            self.menu_stop.setEnabled(self.allow_stop)

    def open_console(self) -> None:
        self.window.showNormal()
        self.window.raise_()
        self.window.activateWindow()

    def switch_project(self, choose: Callable[[], None]) -> None:
        if QtWidgets.QApplication.activeModalWidget() is None:
            self.open_console()
            choose()

    def eventFilter(self, watched: QtCore.QObject, event: QtCore.QEvent) -> bool:
        if (
            watched is self.window
            and event.type() == QtCore.QEvent.Type.Close
            and not self.quitting
        ):
            # The menu can reopen a hidden console. Without a tray this filter isn't installed.
            self.window.hide()
            event.ignore()
            return True
        return bool(super().eventFilter(watched, event))

    def quit_desktop(self) -> None:
        self.quitting = True
        self.tray.hide()
        QtWidgets.QApplication.quit()

    def start(self) -> None:
        start_runtime = self.start_runtime
        if not self.allow_start or start_runtime is None or self._modal_open():
            return
        self.open_console()
        password, accepted = QtWidgets.QInputDialog.getText(
            self.window,
            "Start Jeff",
            "PostgreSQL password for this Jeff installation (not saved):",
            QtWidgets.QLineEdit.EchoMode.Password,
            inputMethodHints=QtCore.Qt.InputMethodHint.ImhSensitiveData,
        )
        if accepted and password and self.allow_start:
            # Only this worker call holds the password; the GUI does not save or echo it.
            self.submit(lambda: lifecycle_result("start", lambda: start_runtime(password)))

    def stop(self) -> None:
        if not self.allow_stop or self._modal_open():
            return
        self.open_console()
        response = QtWidgets.QMessageBox.question(
            self.window,
            "Stop Jeff?",
            "Stop this Jeff daemon and end its active work? PostgreSQL is not stopped.",
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No,
        )
        if response == QtWidgets.QMessageBox.StandardButton.Yes and self.allow_stop:
            self.submit(lambda: lifecycle_result("stop", lambda: self.control().stop()))

    def settings(self) -> None:
        self._show_settings(voice_first=False)

    def open_voice_settings(self) -> None:
        """Open the Voice tab; the ordinary Settings disarm path still runs."""
        self._show_settings(voice_first=True)

    def _show_settings(self, *, voice_first: bool) -> None:
        """Disarm first so the settings shortcut test owns the only registration."""
        if self._modal_open():
            return
        self.before_settings()
        self.open_console()
        dialog = QtWidgets.QDialog(self.window)
        dialog.setWindowTitle("Jeff — Desktop settings")
        dialog.setMinimumWidth(520)
        layout = QtWidgets.QVBoxLayout(dialog)
        tabs = QtWidgets.QTabWidget(dialog)
        general_page, voice_page = QtWidgets.QWidget(), QtWidgets.QWidget()
        general_layout = QtWidgets.QVBoxLayout(general_page)
        voice_layout = QtWidgets.QVBoxLayout(voice_page)
        tabs.addTab(general_page, "General")
        tabs.addTab(voice_page, "Voice")
        if voice_first:
            tabs.setCurrentWidget(voice_page)
        layout.addWidget(tabs)
        quiet = QtWidgets.QCheckBox("Quiet mode for this desktop session")
        quiet.setEnabled(self.quiet.isEnabled())
        quiet.setChecked(self.quiet.isChecked())
        quiet.toggled.connect(self.quiet.setChecked)
        general_layout.addWidget(quiet)
        general_help = QtWidgets.QLabel(
            "Database and execution settings are managed outside the desktop."
        )
        general_help.setWordWrap(True)
        general_layout.addWidget(general_help)
        general_layout.addStretch()
        voice = ShortcutSettings(self.shortcut, self._select_shortcut, self.register_shortcut)
        voice_layout.addWidget(voice)
        self.voice_settings(voice_layout)
        voice_layout.addStretch()
        done = QtWidgets.QPushButton("Done")
        done.clicked.connect(dialog.accept)
        layout.addWidget(done)
        try:
            dialog.exec()
        finally:
            voice.stop_test()
            dialog.deleteLater()

    def _select_shortcut(self, shortcut: Shortcut) -> None:
        self.shortcut = shortcut

    @staticmethod
    def _modal_open() -> bool:
        return QtWidgets.QApplication.activeModalWidget() is not None
