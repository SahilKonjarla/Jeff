"""Run the real desktop in a local bundle against explicit M06 proof paths.

The bundle owns permission UI. The fixture-scoped clients, speech worker, and
lazy key lookup are proof composition, not ordinary desktop startup behavior.
"""

import json
import os
import stat
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from uuid import UUID

from jeff.application.execution import (
    FreshExecutionCall,
    FreshExecutionReply,
    fresh_execution_failure,
)
from jeff.application.speech_fallback import LocalEngineFailure, SpeechFallbackPolicy, SpeechMode
from jeff.infrastructure.mac_audio import MicrophonePermission, diagnose_microphone
from jeff.infrastructure.openai_transcription import TranscriptionTransport
from jeff.infrastructure.openai_transcription_https import OpenAITranscriptionHTTPS
from scripts.m07_cloud_stt import ProofCloudSTT
from scripts.m07_cloud_tts import ProofSpeechOutput
from scripts.m07_mic_check import PermissionGate, _bundle_request
from scripts.m07_openai_credential import read_openai_key
from scripts.m07_openai_realtime import NativeRealtimeSocket, OpenAIRealtimePlayback


def _proof_paths(args: list[str]) -> tuple[Path, Path]:
    if len(args) != 2:
        raise ValueError("Pass both M06 proof installation paths with open --args.")
    data, runtime = (Path(arg) for arg in args)
    for path in (data, runtime):
        if not path.is_absolute() or path.resolve(strict=True) != path:
            raise ValueError("Proof paths must be existing, absolute, canonical directories.")
        info = path.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("Proof paths must be private directories owned by this user.")
    if data == runtime:
        raise ValueError("Pass separate data and runtime paths from the M06 proof setup.")
    marker = data / "postgresql.json"
    fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or not 1 <= info.st_size <= 256
        ):
            raise ValueError("Invalid proof database marker.")
        raw = os.read(fd, 257)
        if len(raw) != info.st_size or json.loads(raw) != {"database": "jeff_cli_proof_testing"}:
            raise ValueError("This app only attaches to the jeff_cli_proof_testing installation.")
    finally:
        os.close(fd)
    return data, runtime


_PLAYBACK_CHECK_REPLY = (
    "This is a synthetic playback check. Please press Stop speaking now. "
    "If playback continues, you will hear this final sentence."
)


def main(*, cloud_transport: TranscriptionTransport | None = None) -> int:
    """Run the isolated fixture console without sharing ordinary Desktop permission."""
    from PySide6 import QtCore, QtWidgets  # type: ignore[import-not-found,unused-ignore]

    app = QtWidgets.QApplication(["Jeff Desktop Proof"])
    if app.platformName() != "cocoa":
        return 1
    args = sys.argv[1:]
    playback_check = len(args) == 3 and args[-1] == "--synthetic-playback-check"
    speech_enabled = playback_check or (len(args) == 3 and args[-1] == "--local-speech")
    try:
        data, runtime = _proof_paths(args[:-1] if speech_enabled else args)
        gate = PermissionGate(_bundle_request())
    except (OSError, ValueError, RuntimeError, AttributeError):
        QtWidgets.QMessageBox.warning(
            None,
            "Jeff Desktop Proof",
            "Could not verify the proof installation or launcher. Pass both private, absolute "
            "M06 paths with open --args. The data path must select jeff_cli_proof_testing.",
        )
        return 1
    os.environ["JEFF_DATA_DIR"], os.environ["JEFF_RUNTIME_DIR"] = str(data), str(runtime)

    from jeff.bootstrap.desktop_voice import desktop_voice_devices
    from jeff.bootstrap.runtime import (
        create_fresh_execution_client,
        create_project_client,
        create_runtime_controller,
    )
    from jeff.bootstrap.runtime.clients import fresh_for_instance
    from jeff.infrastructure.mac_pcm_output import MacPCMOutput
    from jeff.infrastructure.mac_speech_playback import play_activation_tone
    from jeff.infrastructure.ollama_speech import SPEECH_VOICES, OllamaSpeech
    from jeff.infrastructure.streaming_speech import StreamingPlayback
    from jeff.interfaces.desktop.inbox import InboxResult, request_inbox
    from jeff.interfaces.desktop.session import ConsoleSession
    from jeff.interfaces.desktop.voice_pipeline import VoicePipeline, VoiceScope, spoken_branch
    from jeff.interfaces.desktop.voice_preview import (
        NO_LIVE_OPTIONS,
        VoiceLiveOptions,
        VoicePreview,
    )
    from jeff.interfaces.desktop.window import ConsoleWindow

    # Keep daemon Start and general execution out of the proof. The only job mutations
    # go through the existing explicit review and Start controls for the synthetic fixture.
    worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jeff-proof-speech")
    preview_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jeff-proof-preview")
    playback_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jeff-proof-playback")
    ollama, preview_ollama, speaker = OllamaSpeech(), OllamaSpeech(), OllamaSpeech()
    voice = "default"

    root = Path(__file__).resolve().parent.parent
    fixture = root / "examples" / "sandbox-project"
    if playback_check:
        cloud_transport = None
    elif speech_enabled and cloud_transport is None:
        cloud_transport = OpenAITranscriptionHTTPS(lambda: read_openai_key(root))
    cloud = ProofCloudSTT(
        cloud_transport, ollama.transcribe, allowed_scope=lambda scope: scope.directory == fixture
    )
    realtime: OpenAIRealtimePlayback | None = None
    if speech_enabled:
        try:
            socket = NativeRealtimeSocket()
        except (AttributeError, OSError):
            pass  # Existing proof bundles lack the optional native entry points.
        else:
            realtime = OpenAIRealtimePlayback(socket.connect, lambda: read_openai_key(root))

    check_used = Event()

    def checked_branch(scope: VoiceScope) -> str | None:
        if playback_check:
            return _PLAYBACK_CHECK_REPLY if scope.directory == fixture else None
        return spoken_branch(create_project_client(), scope)

    def stream_reply(text: str, scope: VoiceScope, notification: bool) -> StreamingPlayback:
        selected = voice
        cancelled, cloud_attempt = Event(), Event()
        initial = cloud.policy()
        fixture_reply = scope.directory == fixture and not notification
        synthetic_reply = playback_check and fixture_reply and text == _PLAYBACK_CHECK_REPLY
        fallback = realtime if fixture_reply and (not playback_check or synthetic_reply) else None

        def eligible_policy() -> SpeechFallbackPolicy:
            current = cloud.policy()
            if current is not initial or (
                playback_check and check_used.is_set() and not cloud_attempt.is_set()
            ):
                return SpeechFallbackPolicy(SpeechMode.LOCAL_ONLY)
            return current

        def local(reply: str, emit: Callable[[bytes], None]) -> None:
            if synthetic_reply and not check_used.is_set():
                raise LocalEngineFailure("Injected synthetic playback-only failure")
            speaker.stream_speech(reply, selected, emit)

        def mark_attempt() -> None:
            if synthetic_reply:
                check_used.set()
            cloud_attempt.set()

        policy = ProofSpeechOutput(eligible_policy, local, fallback, on_cloud_attempt=mark_attempt)

        def produce(emit: Callable[[bytes], None]) -> None:
            policy.speak(
                text,
                emit,
                scope_current=lambda: not cancelled.is_set(),
                cancelled=cancelled.is_set,
            )

        return StreamingPlayback(
            playback_worker,
            produce,
            speaker.cancel,
            MacPCMOutput(),
            cancelled=cancelled,
            cloud_attempted=cloud_attempt,
        )

    pipeline = (
        VoicePipeline(
            worker,
            ollama.transcribe,
            checked_branch,
            stream_scoped=stream_reply,
            cancel_work=ollama.cancel,
            preview_test_intent=True,
            select_failures=lambda scope: console.failure_lookup(scope),
            measure=True,
            scoped_recognize=cloud.recognize if cloud.available else None,
        )
        if speech_enabled
        else None
    )

    def request_fixture_action(call: FreshExecutionCall, instance: UUID) -> FreshExecutionReply:
        if call.directory != fixture or call.operation not in {
            "propose",
            "approve",
            "deny",
            "start",
            "show",
            "tests.results",
        }:
            return FreshExecutionReply(
                ok=False,
                request_id=call.request_id,
                operation=call.operation,
                error=fresh_execution_failure("execution_unavailable"),
            )
        return fresh_for_instance(call, instance)

    def read_fixture_notifications(directory: Path) -> InboxResult:
        if directory != fixture:
            return InboxResult("Spoken notifications are limited to the synthetic fixture.")
        return request_inbox(create_fresh_execution_client, directory, "watch.pending")

    def add_proof_voice_settings(layout: QtWidgets.QVBoxLayout) -> None:
        if speech_enabled:
            choice = QtWidgets.QComboBox()
            choice.setAccessibleName("Ollama speech voice")
            choice.addItems([label for label, _ in SPEECH_VOICES])
            choice.setCurrentIndex(
                next(i for i, (_, value) in enumerate(SPEECH_VOICES) if value == voice)
            )
            output = QtWidgets.QGroupBox("Ollama speech voice")
            output_layout = QtWidgets.QVBoxLayout(output)
            output_layout.addWidget(choice)
            layout.addWidget(output)

            def select_voice(index: int) -> None:
                nonlocal voice
                if 0 <= index < len(SPEECH_VOICES):
                    voice = SPEECH_VOICES[index][1]

            choice.currentIndexChanged.connect(select_voice)
            routing = QtWidgets.QGroupBox("Speech routing")
            routes = QtWidgets.QVBoxLayout(routing)
            modes = (SpeechMode.STANDARD, SpeechMode.LOCAL_ONLY, SpeechMode.OFFLINE)
            mode = QtWidgets.QComboBox()
            mode.setAccessibleName("Speech routing mode")
            mode.addItems(["Standard", "Local only", "Offline"])
            mode.setCurrentIndex(modes.index(cloud.policy().mode))
            routes.addWidget(mode)
            cloud_stt = QtWidgets.QCheckBox("Allow OpenAI transcription fallback")
            cloud_stt.setChecked(cloud.policy().cloud_stt)
            cloud_stt.setEnabled(cloud.available)
            routes.addWidget(cloud_stt)
            cloud_tts = QtWidgets.QCheckBox("Allow OpenAI playback fallback (AI-generated)")
            cloud_tts.setChecked(cloud.policy().cloud_tts)
            cloud_tts.setEnabled(realtime is not None)
            if realtime is None:
                cloud_tts.setToolTip("Rebuild Desktop Proof for native OpenAI playback support.")
            routes.addWidget(cloud_tts)
            help_text = QtWidgets.QLabel(
                "Ollama is tried first. Standard mode can send the released clip to OpenAI "
                "for transcription, or the reply text only for playback. OpenAI Realtime "
                "lists up to 30 days of default abuse-monitoring retention. "
                "Both fallbacks are off by default. Spoken alerts stay local."
            )
            help_text.setWordWrap(True)
            routes.addWidget(help_text)
            if playback_check:
                notice = QtWidgets.QLabel(
                    "Synthetic playback check: ask the branch question in the sandbox. "
                    "Transcription stays local. Only one playback attempt can send the test reply."
                )
                notice.setWordWrap(True)
                routes.addWidget(notice)
            layout.addWidget(routing)

            def update_route() -> None:
                index = mode.currentIndex()
                if 0 <= index < len(modes):
                    cloud.configure(
                        modes[index],
                        opted_in=cloud_stt.isChecked(),
                        playback=realtime is not None and cloud_tts.isChecked(),
                    )

            cloud_stt.toggled.connect(update_route)
            cloud_tts.toggled.connect(update_route)
            mode.currentIndexChanged.connect(update_route)

        diagnostics = QtWidgets.QGroupBox("Microphone diagnostics")
        rows = QtWidgets.QVBoxLayout(diagnostics)
        status = QtWidgets.QLabel()
        status.setWordWrap(True)
        request = QtWidgets.QPushButton("Request microphone access")
        rows.addWidget(status)
        rows.addWidget(request)
        layout.addWidget(diagnostics)
        timer = QtCore.QTimer(diagnostics)
        timer.setInterval(500)

        def refresh() -> None:
            result = diagnose_microphone()
            permission = result.permission
            request.setVisible(gate.can_request(permission))
            status.setText(
                f"Permission: {permission.value.replace('_', ' ')}\n"
                f"Input: {result.input_name or result.input_status.value.replace('_', ' ')}"
            )
            if permission is not MicrophonePermission.NOT_DETERMINED:
                timer.stop()

        def ask_permission() -> None:
            if gate.request(diagnose_microphone().permission):
                timer.start()
                refresh()
            else:
                request.setEnabled(False)
                status.setText("Permission request refused. No capture attempted.")

        status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        request.clicked.connect(ask_permission)
        timer.timeout.connect(refresh)
        refresh()

    console = ConsoleWindow(
        ConsoleSession(
            create_project_client,
            create_runtime_controller,
            voice_proposal=request_fixture_action if speech_enabled else None,
            voice_review=request_fixture_action if speech_enabled else None,
        ),
        voice_pipeline=pipeline,
        notification_read=read_fixture_notifications if speech_enabled else None,
        voice_settings=add_proof_voice_settings,
        voice_devices=desktop_voice_devices(retain_audio=speech_enabled),
        voice_live=(
            VoiceLiveOptions(
                VoicePreview(preview_worker, preview_ollama.transcribe, preview_ollama.cancel),
                play_activation_tone,
            )
            if speech_enabled
            else NO_LIVE_OPTIONS
        ),
    )
    console.window.setWindowTitle("Jeff Desktop Proof — isolated M07 check")
    console.window.show()
    try:
        return int(app.exec())
    finally:
        console.dispose()
        for executor in (worker, preview_worker, playback_worker):
            executor.shutdown(wait=False, cancel_futures=True)
