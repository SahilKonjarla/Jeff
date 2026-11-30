"""Offscreen desktop voice wiring; all microphone and shortcut calls are fakes."""

from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

import pytest

from jeff.interfaces.desktop.mac_hotkey import HotkeyUnavailable
from jeff.interfaces.desktop.voice_capture import CaptureEvent
from jeff.interfaces.desktop.voice_shortcut import DEFAULT_SHORTCUT, Shortcut

if TYPE_CHECKING:
    from PySide6.QtWidgets import QApplication, QWidget  # type: ignore[import-not-found,unused-ignore]

    from jeff.interfaces.desktop.voice_controls import VoiceControls


class FakeCapture:
    capture_may_be_open = False
    calls = 0
    fail_close = False

    def press(self) -> CaptureEvent:
        self.calls += 1
        self.capture_may_be_open = True
        return CaptureEvent.OPENED

    def release(self) -> CaptureEvent:
        if self.fail_close:
            return CaptureEvent.CLOSE_UNCONFIRMED
        self.capture_may_be_open = False
        return CaptureEvent.RELEASED

    def poll(self) -> CaptureEvent | None:
        return None

    def shutdown(self) -> CaptureEvent | None:
        if self.fail_close:
            return CaptureEvent.CLOSE_UNCONFIRMED
        self.capture_may_be_open = False
        return CaptureEvent.SHUTDOWN


class Rig:
    def __init__(self, app: "QApplication", window: "QWidget") -> None:
        from jeff.interfaces.desktop.voice_controls import VoiceControls

        self.app, self.window = app, window
        self.capture = FakeCapture()
        self.edge: Callable[[bool], None] = lambda _: None
        self.registered: list[Shortcut] = []
        self.closed = 0
        self.problem: str | None = None
        self.conflict = False
        self.now = 0.0
        self.voice: VoiceControls = VoiceControls(
            window,
            lambda: DEFAULT_SHORTCUT,
            capture=lambda: self.capture,
            register=self.register,
            input_problem=lambda: self.problem,
            clock=lambda: self.now,
            wall=lambda: self.now,
        )

    def register(self, shortcut: Shortcut, edge: Callable[[bool], None]) -> "Rig":
        if self.conflict:
            raise HotkeyUnavailable("Shortcut unavailable.")
        self.registered.append(shortcut)
        self.edge = edge
        return self

    def close(self) -> None:
        self.closed += 1

    def start(self) -> None:
        self.voice.set_ready(True)
        self.voice.arm_button.click()
        self.edge(True)
        self.app.processEvents()
        assert self.capture.capture_may_be_open


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    app = widgets.QApplication.instance() or widgets.QApplication([])
    window = widgets.QWidget()
    current = Rig(app, window)
    window.show()
    app.processEvents()
    try:
        yield current
    finally:
        current.voice.dispose()
        window.close()
        app.processEvents()


def test_arm_registers_without_opening_and_tracks_release(rig: Rig) -> None:
    rig.voice.arm_button.click()
    assert rig.registered == []
    rig.voice.set_ready(True)
    rig.voice.arm_button.click()
    assert rig.registered == [DEFAULT_SHORTCUT]
    assert rig.capture.calls == 0
    rig.edge(True)
    rig.app.processEvents()
    assert "STARTING" in rig.voice.status.text()
    rig.voice.poll()
    assert "CAPTURING" in rig.voice.status.text()
    rig.edge(False)
    rig.app.processEvents()
    assert not rig.capture.capture_may_be_open
    assert "Mic OFF" in rig.voice.status.text()


@pytest.mark.parametrize("cause", ["hide", "disconnect", "quit", "clock gap"])
def test_lifecycle_stops_capture_and_ignores_stale_edges(rig: Rig, cause: str) -> None:
    rig.start()
    old = rig.edge
    if cause == "hide":
        rig.window.hide()
    elif cause == "disconnect":
        rig.voice.set_ready(False)
        rig.voice.set_ready(True)
    elif cause == "quit":
        rig.voice.dispose()
    else:
        rig.now = 10.0
        rig.voice.poll()
    old(True)
    rig.app.processEvents()
    assert not rig.capture.capture_may_be_open
    assert rig.closed == rig.capture.calls == len(rig.registered) == 1
    assert "Mic OFF" in rig.voice.status.text()


def test_unconfirmed_closure_is_not_off_and_blocks_rearm(rig: Rig) -> None:
    rig.start()
    rig.capture.fail_close = True
    rig.edge(False)
    rig.app.processEvents()
    assert "cleanup unconfirmed" in rig.voice.status.text()
    assert "Mic OFF" not in rig.voice.status.text()
    assert not rig.voice.arm_button.isEnabled()
    assert rig.closed == 1


def test_permission_and_shortcut_conflict_never_open_input(rig: Rig) -> None:
    rig.voice.set_ready(True)
    rig.problem = "Microphone permission: not_determined for this desktop process."
    rig.voice.arm_button.click()
    assert "not_determined" in rig.voice.status.text()
    assert not rig.registered
    rig.problem = None
    rig.conflict = True
    rig.voice.arm_button.click()
    assert "Shortcut unavailable" in rig.voice.status.text()
    assert not rig.registered and rig.capture.calls == 0
