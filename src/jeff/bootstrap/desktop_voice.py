"""Compose native voice devices only when the macOS desktop is requested."""

import ctypes as c
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass

from PySide6 import QtCore, QtWidgets  # type: ignore[import-not-found,unused-ignore]

from jeff.application.dispatch import ProjectClient
from jeff.application.voice_diagnostics import AudioRoute, MicrophonePermission
from jeff.application.voice_shortcut import Registration, Shortcut, unavailable_shortcut
from jeff.infrastructure.mac_audio import (
    DefaultInputStatus,
    MicrophoneDiagnostics,
    diagnose_microphone,
    diagnose_speaker,
)
from jeff.infrastructure.mac_audio_capture import MicrophoneCapture
from jeff.infrastructure.mac_hotkey import MacHotkey
from jeff.infrastructure.mac_pcm_output import MacPCMOutput
from jeff.infrastructure.mac_speech_playback import play_activation_tone
from jeff.infrastructure.ollama_speech import SPEECH_VOICES, OllamaSpeech
from jeff.infrastructure.streaming_speech import StreamingPlayback
from jeff.interfaces.desktop.voice_controls import VoiceDevices
from jeff.interfaces.desktop.voice_pipeline import VoicePipeline, spoken_branch
from jeff.interfaces.desktop.voice_preview import VoiceLiveOptions, VoicePreview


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


@dataclass(frozen=True)
class LocalDesktopSpeech:
    """Voice wiring valid only for the lifetime of one app session."""

    pipeline: VoicePipeline
    live: VoiceLiveOptions
    settings: Callable[[QtWidgets.QVBoxLayout], None]


@contextmanager
def desktop_local_speech(client: Callable[[], ProjectClient]) -> Iterator[LocalDesktopSpeech]:
    """Own the local speech adapters for one disarmed-at-start desktop session."""
    recognizer, preview_engine, speaker = OllamaSpeech(), OllamaSpeech(), OllamaSpeech()
    recognition = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jeff-voice")
    preview = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jeff-preview")
    playback = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jeff-playback")
    voice_index = 0

    def voice_settings(layout: QtWidgets.QVBoxLayout) -> None:
        group = QtWidgets.QGroupBox("Ollama speech voice")
        rows = QtWidgets.QVBoxLayout(group)
        choice = QtWidgets.QComboBox()
        choice.setAccessibleName("Ollama speech voice")
        choice.addItems([label for label, _ in SPEECH_VOICES])
        choice.setCurrentIndex(voice_index)

        def select(index: int) -> None:
            nonlocal voice_index
            if 0 <= index < len(SPEECH_VOICES):
                voice_index = index

        choice.currentIndexChanged.connect(select)
        rows.addWidget(choice)
        layout.addWidget(group)

    def stream(text: str) -> StreamingPlayback:
        # Snapshot the session choice before the playback worker starts.
        voice = SPEECH_VOICES[voice_index][1]
        return StreamingPlayback(
            playback,
            lambda emit: speaker.stream_speech(text, voice, emit),
            speaker.cancel,
            MacPCMOutput(),
        )

    try:
        pipeline = VoicePipeline(
            recognition,
            recognizer.transcribe,
            lambda scope: spoken_branch(client(), scope),
            stream_speak=stream,
            cancel_work=recognizer.cancel,
            preview_test_intent=True,
        )
        live = VoiceLiveOptions(
            VoicePreview(preview, preview_engine.transcribe, preview_engine.cancel),
            play_activation_tone,
        )
        yield LocalDesktopSpeech(pipeline, live, voice_settings)
    finally:
        for engine in (recognizer, preview_engine, speaker):
            engine.cancel()
        for worker in (recognition, preview, playback):
            worker.shutdown(wait=False, cancel_futures=True)


def bundled_microphone_request() -> Callable[[], bool] | None:
    """Only the dedicated native Jeff.app launcher exports this permission adapter."""
    try:
        request = c.CDLL(None).JeffDesktopRequestMicrophone
    except (AttributeError, OSError):
        return None
    request.argtypes, request.restype = [], c.c_int
    return lambda: request() == 1


def desktop_device_settings(
    request: Callable[[], bool],
    read: Callable[[], MicrophoneDiagnostics] = diagnose_microphone,
    read_output: Callable[[], AudioRoute] = diagnose_speaker,
) -> Callable[[QtWidgets.QVBoxLayout], None]:
    """Read device defaults and admit one separate, explicit microphone prompt."""
    attempted = False

    def add_settings(layout: QtWidgets.QVBoxLayout) -> None:
        group = QtWidgets.QGroupBox("Microphone diagnostics")
        rows = QtWidgets.QVBoxLayout(group)
        status = QtWidgets.QLabel()
        status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        status.setWordWrap(True)
        button = QtWidgets.QPushButton("Request microphone access")
        rows.addWidget(status)
        rows.addWidget(button)
        layout.addWidget(group)
        timer = QtCore.QTimer(group)
        timer.setInterval(500)
        refused = False
        polls = 0

        def refresh() -> None:
            nonlocal polls
            info = read()
            pending = info.permission is MicrophonePermission.NOT_DETERMINED
            button.setEnabled(pending and not attempted)
            message = f"Permission: {info.permission.value.replace('_', ' ')}\n"
            message += f"Input: {info.input_name or info.input_status.value.replace('_', ' ')}"
            if info.permission is MicrophonePermission.DENIED:
                message += "\nCheck System Settings → Privacy & Security → Microphone."
            if refused:
                message += "\nPermission request was not started. No capture attempted."
            status.setText(message)
            polls += 1
            if not pending or polls >= 120:
                timer.stop()

        def ask() -> None:
            nonlocal attempted, polls, refused
            if attempted or read().permission is not MicrophonePermission.NOT_DETERMINED:
                refresh()
                return
            attempted = True
            refused = not request()
            polls = 0
            if not refused:
                timer.start()
            refresh()

        button.clicked.connect(ask)
        timer.timeout.connect(refresh)
        refresh()
        _speaker_settings(layout, read_output)

    return add_settings


def _speaker_settings(layout: QtWidgets.QVBoxLayout, read_output: Callable[[], AudioRoute]) -> None:
    group = QtWidgets.QGroupBox("Speaker diagnostics")
    rows = QtWidgets.QVBoxLayout(group)
    output = QtWidgets.QLabel()
    output.setTextFormat(QtCore.Qt.TextFormat.PlainText)
    output.setWordWrap(True)
    button = QtWidgets.QPushButton("Refresh output")

    def refresh() -> None:
        route = read_output()
        output.setText(f"System Default output: {route.description}")

    button.clicked.connect(refresh)
    rows.addWidget(output)
    rows.addWidget(button)
    layout.addWidget(group)
    refresh()
