"""Run the real desktop in the local M07 proof bundle, against explicit proof paths."""

import json
import os
import stat
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID

from jeff.application.execution import (
    FreshExecutionCall,
    FreshExecutionReply,
    fresh_execution_failure,
)
from jeff.interfaces.desktop.mac_audio import MicrophonePermission, diagnose_microphone
from scripts.m07_mic_check import PermissionGate, _bundle_request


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


def main() -> int:
    from PySide6 import QtCore, QtWidgets  # type: ignore[import-not-found,unused-ignore]

    app = QtWidgets.QApplication(["Jeff Desktop Proof"])
    if app.platformName() != "cocoa":
        return 1
    args = sys.argv[1:]
    speech_enabled = len(args) == 3 and args[-1] == "--local-speech"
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

    from jeff.bootstrap.runtime import (
        create_fresh_execution_client,
        create_project_client,
        create_runtime_controller,
    )
    from jeff.bootstrap.runtime.clients import fresh_for_instance
    from jeff.interfaces.desktop.inbox import InboxResult, request_inbox
    from jeff.interfaces.desktop.mac_speech_playback import MacSpeechPlayback
    from jeff.interfaces.desktop.ollama_speech import OllamaSpeech
    from jeff.interfaces.desktop.session import ConsoleSession
    from jeff.interfaces.desktop.voice_pipeline import VoicePipeline, spoken_branch
    from jeff.interfaces.desktop.window import ConsoleWindow

    # Keep daemon Start and general execution out of the proof. The only job mutations
    # go through the existing explicit review and Start controls for the synthetic fixture.
    worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jeff-proof-speech")
    ollama = OllamaSpeech()
    pipeline = (
        VoicePipeline(
            worker,
            ollama.transcribe,
            lambda scope: spoken_branch(create_project_client(), scope),
            synthesize=ollama.synthesize,
            play=MacSpeechPlayback,
            cancel_work=ollama.cancel,
            preview_test_intent=True,
            select_failures=lambda scope: console.failure_lookup(scope),
            measure=True,
        )
        if speech_enabled
        else None
    )
    fixture = Path(__file__).resolve().parent.parent / "examples" / "sandbox-project"

    def request_fixture_action(call: FreshExecutionCall, instance: UUID) -> FreshExecutionReply:
        if call.directory != fixture or call.operation not in {
            "propose", "approve", "deny", "start", "show", "tests.results",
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

    console = ConsoleWindow(
        ConsoleSession(
            create_project_client,
            create_runtime_controller,
            voice_proposal=request_fixture_action if speech_enabled else None,
            voice_review=request_fixture_action if speech_enabled else None,
        ),
        voice_pipeline=pipeline,
        notification_read=read_fixture_notifications if speech_enabled else None,
    )
    console.window.setWindowTitle("Jeff Desktop Proof — isolated M07 check")
    status = QtWidgets.QLabel()
    request = QtWidgets.QPushButton("Request microphone access")
    row = QtWidgets.QHBoxLayout()
    row.addWidget(status, 1)
    row.addWidget(request)
    console.workspace.root.insertLayout(0, row)
    if speech_enabled:
        console.workspace.root.insertWidget(
            1, QtWidgets.QLabel("Local speech proof: released audio goes to Ollama on this Mac.")
        )
    timer = QtCore.QTimer(console.window)
    timer.setInterval(500)

    def refresh() -> None:
        permission = diagnose_microphone().permission
        request.setVisible(gate.can_request(permission))
        status.setText(f"Desktop proof microphone permission: {permission.value}")
        if permission is not MicrophonePermission.NOT_DETERMINED:
            timer.stop()

    def ask_permission() -> None:
        if gate.request(diagnose_microphone().permission):
            timer.start()
            refresh()
        else:
            request.setEnabled(False)
            status.setText("Permission request refused. No capture attempted.")

    request.clicked.connect(ask_permission)
    timer.timeout.connect(refresh)
    refresh()
    console.window.show()
    try:
        return int(app.exec())
    finally:
        console.dispose()
        worker.shutdown(wait=False, cancel_futures=True)
