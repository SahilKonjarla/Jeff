"""Compose native voice devices only when the macOS desktop is requested."""

from collections.abc import Callable

from PySide6 import QtWidgets  # type: ignore[import-not-found,unused-ignore]

from jeff.application.voice_shortcut import Registration, Shortcut, unavailable_shortcut
from jeff.infrastructure.mac_audio import (
    DefaultInputStatus,
    MicrophonePermission,
    diagnose_microphone,
)
from jeff.infrastructure.mac_audio_capture import MicrophoneCapture
from jeff.infrastructure.mac_hotkey import MacHotkey
from jeff.interfaces.desktop.voice_controls import VoiceDevices


def _input_problem() -> str | None:
    result = diagnose_microphone()
    if result.permission is not MicrophonePermission.AUTHORIZED:
        return f"Microphone permission: {result.permission.value} for this desktop process."
    if result.input_status is not DefaultInputStatus.AVAILABLE:
        return f"System Default microphone: {result.input_status.value}."
    return None


def desktop_voice_devices(*, retain_audio: bool = False) -> VoiceDevices:
    """Supply the same device adapters to ordinary desktop and isolated proof."""

    def register(chord: Shortcut, edge: Callable[[bool], None]) -> Registration:
        if QtWidgets.QApplication.platformName() != "cocoa":
            return unavailable_shortcut(chord, edge)
        return MacHotkey(chord, edge)

    return VoiceDevices(
        register, lambda: MicrophoneCapture(retain_audio=retain_audio), _input_problem
    )
