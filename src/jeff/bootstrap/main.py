"""Lazy public CLI composition; only the daemon composes question execution."""

import os
import subprocess
import sys
import time
from importlib.util import find_spec
from pathlib import Path
from uuid import UUID

from jeff.application.execution.pty_terminal import TerminalAttachment
from jeff.application.projects import Failure
from jeff.application.runtime import ControlFault, ControlSuccess
from jeff.application.voice_diagnostics import VoiceDeviceReport
from jeff.bootstrap import runtime as _runtime
from jeff.bootstrap.runtime import (
    create_cancellation_client,
    create_execution_client,
    create_fresh_execution_client,
    create_project_client,
    create_runtime_controller,
    create_runtime_diagnostics,
)
from jeff.interfaces.cli import create_app


def _attach_terminal(instance: UUID, job: UUID, session: UUID) -> TerminalAttachment:
    client = _runtime.RuntimeProjectClient(_runtime._selected_layout)
    return client.attach_pty(
        instance, job, session, deadline_ms=time.monotonic_ns() // 1_000_000 + 1500
    )


def _start_terminal(instance: UUID, payload: bytes) -> dict[str, object]:
    from pydantic import RootModel

    from jeff.application.execution.native_pty import NativePtyLaunchCall
    from jeff.infrastructure.runtime_execution.pty_launch import PtyLaunchCall
    from jeff.infrastructure.runtime_ipc.pty_session import PtyStartRequest

    call = RootModel[PtyLaunchCall | NativePtyLaunchCall].model_validate_json(payload).root
    deadline = time.monotonic() + 15
    client = _runtime.RuntimeProjectClient(_runtime._selected_layout)
    result = client.pty_start(
        PtyStartRequest(expected_instance_id=instance, remaining_ms=15000, call=call),
        deadline=deadline,
    )
    return result.model_dump(mode="json")


def _review_terminal(instance: UUID, payload: bytes) -> dict[str, object]:
    from jeff.application.execution.pty_authority import PtyAuthorityOperation
    from jeff.infrastructure.runtime_ipc.pty_session import PtyReviewRequest

    request = PtyReviewRequest(
        expected_instance_id=instance,
        call=PtyAuthorityOperation.model_validate_json(payload),
    )
    client = _runtime.RuntimeProjectClient(_runtime._selected_layout)
    return client.pty_review(request, deadline=time.monotonic() + 6).model_dump(mode="json")


def _start_desktop_runtime(password: str) -> ControlSuccess | Failure:
    """Bind the masked prompt to the same installation and startup pipe as the CLI."""
    return _runtime.RuntimeController(_runtime._selected_layout()).start_with_password(password)


def _desktop_bundle() -> Path:
    return Path(__file__).resolve().parents[3] / ".agent-work" / "temporary" / "Jeff.app"


def _open_desktop(*, configure_voice: bool = False) -> int:
    """Launch the prebuilt local macOS app without importing Qt or starting Jeff."""
    if sys.platform != "darwin":
        print("Jeff desktop is supported on macOS.", file=sys.stderr)
        return 1
    if any(find_spec(package) is None for package in ("PySide6", "shiboken6")):
        print(
            "Install the Jeff desktop extra to use this command: pip install '.[desktop]'",
            file=sys.stderr,
        )
        return 1
    bundle = _desktop_bundle()
    if not (bundle / "Contents" / "MacOS" / "jeff-desktop").is_file():
        print(
            "Build the local Jeff.app from the checkout: "
            ".venv/bin/python -m scripts.build_m07_mic_check --jeff-desktop",
            file=sys.stderr,
        )
        return 1
    try:
        layout = _runtime._selected_layout()
    except ControlFault:
        print("Could not select the Jeff installation for desktop.", file=sys.stderr)
        return 1
    command = [
        "/usr/bin/open",
        "-n",
        str(bundle),
        "--args",
        str(layout.data_dir),
        str(layout.runtime_dir),
    ]
    if configure_voice:
        command.append("--voice-settings")
    try:
        # A different installation may already have an open window. Never silently reuse it.
        subprocess.run(command, check=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        print("Could not launch the local Jeff.app.", file=sys.stderr)
        return 1
    return 0


def open_bundled_desktop() -> int:
    """Run the ordinary Qt console inside its dedicated microphone permission identity."""
    args = sys.argv[1:]
    configure_voice = len(args) == 3 and args[-1] == "--voice-settings"
    if configure_voice:
        args = args[:-1]
    if len(args) != 2 or any(not Path(arg).is_absolute() for arg in args):
        return 1
    from PySide6.QtWidgets import QVBoxLayout  # type: ignore[import-not-found,unused-ignore]

    from jeff.bootstrap.runtime.clients import fresh_for_instance
    from jeff.interfaces.desktop.window import open_console

    from .desktop_voice import (
        bundled_microphone_request,
        desktop_device_settings,
        desktop_local_speech,
        desktop_voice_devices,
    )

    request = bundled_microphone_request()
    if request is None:
        return 1
    os.environ["JEFF_DATA_DIR"], os.environ["JEFF_RUNTIME_DIR"] = args
    with desktop_local_speech(create_project_client) as speech:
        device_settings = desktop_device_settings(request)

        def settings(layout: QVBoxLayout) -> None:
            speech.settings(layout)
            device_settings(layout)

        return open_console(
            create_project_client,
            create_runtime_controller,
            create_fresh_execution_client,
            _start_desktop_runtime,
            voice_devices=desktop_voice_devices(retain_audio=True),
            voice_settings=settings,
            voice_pipeline=speech.pipeline,
            voice_live=speech.live,
            voice_review=fresh_for_instance,
            configure_voice=configure_voice,
        )


def _voice_diagnostics() -> VoiceDeviceReport:
    from jeff.infrastructure.mac_audio import diagnose_voice_devices

    return diagnose_voice_devices()


def _voice_catalog() -> tuple[tuple[str, str], ...]:
    from jeff.infrastructure.ollama_speech import SPEECH_VOICES

    return SPEECH_VOICES


def main() -> None:
    """Help/syntax does not select locations or create/connect to installation state."""
    create_app(
        create_project_client,
        create_runtime_controller,
        create_runtime_diagnostics,
        create_execution_client,
        fresh_execution=create_fresh_execution_client,
        cancellation=create_cancellation_client,
        pty_attach=_attach_terminal,
        pty_start=_start_terminal,
        pty_review=_review_terminal,
        desktop=_open_desktop,
        voice_diagnostics=_voice_diagnostics,
        configure_voice=lambda: _open_desktop(configure_voice=True),
        voice_catalog=_voice_catalog,
    )()
