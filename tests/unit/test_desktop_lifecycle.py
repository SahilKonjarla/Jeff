"""Desktop lifecycle is explicit and reuses the bounded startup pipe."""

import os
import subprocess
from collections.abc import Callable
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
