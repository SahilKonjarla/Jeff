"""Lazy public CLI composition; only the daemon composes question execution."""

import sys
import time
from uuid import UUID

from jeff.application.execution.pty_terminal import TerminalAttachment
from jeff.application.projects import Failure
from jeff.application.runtime import ControlSuccess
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


def _open_desktop() -> int:
    """Import Qt only on desktop launch, preserving CLI-only installs and help."""
    if sys.platform != "darwin":
        print("Jeff desktop is supported on macOS.", file=sys.stderr)
        return 1
    try:
        from jeff.interfaces.desktop.window import open_console

        from .desktop_voice import desktop_voice_devices
    except ModuleNotFoundError as error:
        if error.name not in {"PySide6", "shiboken6"}:
            raise
        print(
            "Install the Jeff desktop extra to use this command: pip install '.[desktop]'",
            file=sys.stderr,
        )
        return 1
    return open_console(
        create_project_client,
        create_runtime_controller,
        create_fresh_execution_client,
        _start_desktop_runtime,
        voice_devices=desktop_voice_devices(),
    )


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
    )()
