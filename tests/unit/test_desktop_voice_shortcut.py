"""Exercise shortcut selection and lifetime without registering a real chord.

Synthetic edge delivery keeps native registration conflicts and cross-app
behavior separate from the settings logic covered here.
"""

from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

import pytest

from jeff.application.voice_shortcut import (
    DEFAULT_SHORTCUT,
    HotkeyUnavailable,
    Shortcut,
    parse_shortcut,
)

if TYPE_CHECKING:
    from jeff.interfaces.desktop.voice_shortcut_settings import ShortcutSettings


def test_default_and_custom_shortcuts_use_mac_physical_key_codes() -> None:
    assert DEFAULT_SHORTCUT == Shortcut("Control+Shift+Space", 0x31, (1 << 12) | (1 << 9))
    assert parse_shortcut(" command + option + j ") == Shortcut(
        "Option+Command+J", 0x26, (1 << 11) | (1 << 8)
    )
    assert parse_shortcut("Control+T").key_code == 0x11
    assert parse_shortcut("Control+U").key_code == 0x20


@pytest.mark.parametrize("invalid", ["", "Space", "Shift+A", "Control+Control+J", "Option+F1"])
def test_reject_chords_outside_supported_scope(invalid: str) -> None:
    with pytest.raises(ValueError, match="Use Control"):
        parse_shortcut(invalid)


class FakeRegistration:
    def __init__(self, chord: Shortcut, edge: Callable[[bool], None]) -> None:
        self.chord, self.edge = chord, edge
        self.close_calls = 0
        self.fail_close = False

    def close(self) -> None:
        self.close_calls += 1
        if self.fail_close:
            raise HotkeyUnavailable("Shortcut removal unconfirmed. Quit Jeff desktop.")


class Harness:
    settings: "ShortcutSettings"

    def __init__(self) -> None:
        self.now = self.wall = 0.0
        self.selected = DEFAULT_SHORTCUT
        self.registrations: list[FakeRegistration] = []
        self.conflict = False

    def select(self, chord: Shortcut) -> None:
        self.selected = chord

    def register(self, chord: Shortcut, edge: Callable[[bool], None]) -> FakeRegistration:
        if self.conflict:
            raise HotkeyUnavailable("Shortcut unavailable. It may already be in use.")
        registration = FakeRegistration(chord, edge)
        self.registrations.append(registration)
        return registration

    def advance(self, seconds: float) -> None:
        self.now += seconds
        self.wall += seconds
        self.settings.poll()


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    from jeff.interfaces.desktop.voice_shortcut_settings import ShortcutSettings

    app = widgets.QApplication.instance() or widgets.QApplication([])
    h = Harness()
    h.settings = ShortcutSettings(h.selected, h.select, h.register, lambda: h.now, lambda: h.wall)
    # Keep the app alive for the lifetime of the widget in this generator fixture.
    try:
        yield h
    finally:
        h.settings.stop_test()
        h.settings.deleteLater()
        app.processEvents()


def test_selection_releases_owned_shortcut_and_drops_stale_events(harness: Harness) -> None:
    ui = harness.settings
    assert harness.registrations == []
    ui.start_test()
    registered = harness.registrations[-1]
    assert registered.chord == DEFAULT_SHORTCUT
    registered.edge(True)
    assert "Press detected" in ui.status.text()
    ui.input.setText("Option+Space")
    ui.apply_shortcut()
    assert registered.close_calls == 1
    assert harness.selected.label == "Option+Space"
    ui.start_test()
    new = harness.registrations[-1]
    registered.edge(True)
    assert "Testing Option+Space" in ui.status.text()
    new.edge(True)
    new.edge(False)
    assert "Release detected" in ui.status.text()
    ui.reset_shortcut()
    assert new.close_calls == 1
    assert harness.selected == DEFAULT_SHORTCUT
    assert len(harness.registrations) == 2


def test_missing_release_requires_an_up_before_accepting_a_new_press(harness: Harness) -> None:
    ui = harness.settings
    ui.start_test()
    edge = harness.registrations[-1].edge
    edge(True)
    for _ in range(5):
        harness.advance(1.0)
    assert "Release not seen" in ui.status.text()
    edge(True)
    assert "Release not seen" in ui.status.text()
    edge(False)
    assert "Release detected" in ui.status.text()
    edge(True)
    assert "Press detected" in ui.status.text()


@pytest.mark.parametrize("gap", ["deadline", "sleep"])
def test_test_ends_without_accepting_a_late_edge(harness: Harness, gap: str) -> None:
    ui = harness.settings
    ui.start_test()
    registration = harness.registrations[-1]
    if gap == "deadline":
        for _ in range(29):
            harness.advance(1.0)
        harness.advance(1.0)
    else:
        # A suspended machine may advance the wall clock but not the monotonic clock.
        harness.wall += 10.0
    registration.edge(True)
    assert "Press detected" not in ui.status.text()
    widgets = pytest.importorskip("PySide6.QtWidgets")
    widgets.QApplication.processEvents()
    assert registration.close_calls == 1
    assert "test ended" in ui.status.text()


def test_conflict_is_visible_and_no_fallback_chord_is_registered(harness: Harness) -> None:
    ui = harness.settings
    harness.conflict = True
    ui.start_test()
    assert "Shortcut unavailable" in ui.status.text()
    assert harness.registrations == []
    assert ui.test.isEnabled()
    assert harness.selected == DEFAULT_SHORTCUT


def test_unconfirmed_teardown_blocks_replacement(harness: Harness) -> None:
    ui = harness.settings
    ui.start_test()
    harness.registrations[-1].fail_close = True
    ui.stop_test()
    assert "removal unconfirmed" in ui.status.text()
    assert not ui.test.isEnabled()
    ui.start_test()
    assert len(harness.registrations) == 1
