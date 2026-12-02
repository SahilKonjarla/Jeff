"""Desktop lifecycle is explicit and reuses the bounded startup pipe."""

import os
import subprocess
from collections.abc import Callable
from typing import Any
from unittest.mock import Mock

import pytest

from jeff.application.runtime import ControlSuccess, RuntimeControl
from jeff.infrastructure.runtime_process import _startup_stdin
from jeff.interfaces.desktop.session import ProjectAnswer


def test_startup_pipe_uses_explicit_password_not_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Distinct synthetic values detect accidental fallback to the CLI environment.
    monkeypatch.setenv("JEFF_POSTGRES_PASSWORD", "synthetic-cli-value")
    with _startup_stdin("synthetic-desktop-value") as pipe:
        assert os.read(pipe, 512) == b"synthetic-desktop-value"
        assert os.read(pipe, 1) == b""
    with _startup_stdin(None) as pipe:
        assert pipe == subprocess.DEVNULL
    assert os.environ["JEFF_POSTGRES_PASSWORD"] == "synthetic-cli-value"


def test_menu_bar_mirrors_microphone_activity_without_an_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    from jeff.interfaces.desktop import lifecycle
    from jeff.interfaces.desktop.icons import jeff_icon
    from jeff.interfaces.desktop.voice_controls import MicrophoneActivity

    app = widgets.QApplication.instance() or widgets.QApplication([])
    window = widgets.QWidget()
    tray = Mock()
    tray.isSystemTrayAvailable.return_value = True
    icon = jeff_icon("tray-mic")
    assert not icon.isNull() and icon.isMask()
    icons = Mock(side_effect=lambda variant: variant)
    monkeypatch.setattr(lifecycle, "jeff_icon", icons)
    controls = lifecycle.DesktopControls(
        window, tray, widgets.QCheckBox("Quiet", window), None, Mock(), Mock(), Mock()
    )
    try:
        assert controls.menu_mic is not None and not controls.menu_mic.isEnabled()
        assert controls.menu_mic.text() == "Microphone: Off"
        tray.setIcon.assert_called_with("tray")
        for activity in (
            MicrophoneActivity.STARTING,
            MicrophoneActivity.CAPTURING,
            MicrophoneActivity.CLEANUP_UNCONFIRMED,
            MicrophoneActivity.OFF,
        ):
            controls.update_microphone_activity(activity)
            expected = f"Microphone: {activity.value}"
            assert controls.menu_mic.text() == expected
            tray.setToolTip.assert_called_with(f"Jeff · {expected}")
            icon_name = "tray" if activity is MicrophoneActivity.OFF else "tray-mic"
            tray.setIcon.assert_called_with(icon_name)
    finally:
        controls.quitting = True
        window.close()
        app.processEvents()


def test_open_voice_settings_selects_voice_without_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    from jeff.interfaces.desktop.lifecycle import DesktopControls

    app = widgets.QApplication.instance() or widgets.QApplication([])
    window = widgets.QWidget()
    tray = Mock()
    tray.isSystemTrayAvailable.return_value = False
    before, register = Mock(), Mock()
    controls = DesktopControls(
        window,
        tray,
        widgets.QCheckBox("Quiet", window),
        None,
        Mock(),
        Mock(),
        Mock(),
        before_settings=before,
        register_shortcut=register,
    )
    seen: list[str] = []

    def fake_exec(dialog: Any) -> int:
        tabs = dialog.findChild(widgets.QTabWidget)
        seen.append(tabs.tabText(tabs.currentIndex()))
        return 0

    monkeypatch.setattr(widgets.QDialog, "exec", fake_exec)
    try:
        controls.open_voice_settings()
        assert seen == ["Voice"]
        before.assert_called_once_with()
        register.assert_not_called()
    finally:
        window.close()
        app.processEvents()


def test_window_lifecycle_requires_explicit_action(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    from jeff.interfaces.desktop.lifecycle import DesktopControls

    app = widgets.QApplication.instance() or widgets.QApplication([])
    window = widgets.QWidget()
    tray = widgets.QSystemTrayIcon(window)
    quiet = widgets.QCheckBox("Quiet", window)
    start = Mock(return_value=ControlSuccess.model_validate({"data": {"state": "stopped"}}))
    control = Mock(spec=RuntimeControl)
    control.stop.return_value = ControlSuccess.model_validate({"data": {"state": "stopped"}})
    queued: list[Callable[[], ProjectAnswer]] = []
    controls = DesktopControls(window, tray, quiet, start, lambda: control, queued.append, Mock())
    try:
        controls.sync(idle=True, stopped=True, running=False)
        assert controls.start_button.isEnabled() and not controls.stop_button.isEnabled()
        monkeypatch.setattr(widgets.QInputDialog, "getText", lambda *a, **kw: ("ignored", False))
        controls.start_button.click()
        assert not queued
        monkeypatch.setattr(widgets.QInputDialog, "getText", lambda *a, **kw: ("synthetic", True))
        controls.start_button.click()
        start.assert_not_called()
        assert len(queued) == 1
        assert "unconfirmed" in queued.pop()().message
        start.assert_called_once_with("synthetic")

        controls.sync(idle=True, stopped=False, running=True)
        assert controls.stop_button.isEnabled() and not controls.start_button.isEnabled()
        monkeypatch.setattr(
            widgets.QMessageBox,
            "question",
            lambda *a: widgets.QMessageBox.StandardButton.Yes,
        )
        controls.stop_button.click()
        control.stop.assert_not_called()
        assert len(queued) == 1
        assert queued.pop()().message == "Jeff daemon stopped."
        control.stop.assert_called_once_with()
    finally:
        controls.quitting = True
        window.close()
        tray.hide()
        app.processEvents()
