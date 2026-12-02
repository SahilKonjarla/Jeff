"""Lazy CLI composition; concrete adapters remain bootstrap's responsibility."""

from collections.abc import Callable
from uuid import UUID

import typer

from jeff.application.diagnostics import RuntimeDiagnostics
from jeff.application.dispatch import ProjectClient
from jeff.application.execution import ExecutionCancelClient, ExecutionClient, FreshExecutionClient
from jeff.application.execution.pty_terminal import TerminalAttachment
from jeff.application.runtime import RuntimeControl
from jeff.application.voice_diagnostics import VoiceDeviceReport

from . import (
    execution_commands,
    history_commands,
    project_commands,
    review_commands,
    runtime_commands,
    voice_commands,
)


def create_app(
    client: Callable[[], ProjectClient],
    control: Callable[[], RuntimeControl],
    diagnostics: Callable[[], RuntimeDiagnostics] | None = None,
    execution: Callable[[], ExecutionClient] | None = None,
    fresh_execution: Callable[[], FreshExecutionClient] | None = None,
    cancellation: Callable[[], ExecutionCancelClient] | None = None,
    pty_attach: Callable[[UUID, UUID, UUID], TerminalAttachment] | None = None,
    pty_start: Callable[[UUID, bytes], dict[str, object]] | None = None,
    pty_review: Callable[[UUID, bytes], dict[str, object]] | None = None,
    *,
    desktop: Callable[[], int] | None = None,
    voice_diagnostics: Callable[[], VoiceDeviceReport] | None = None,
    configure_voice: Callable[[], int] | None = None,
    voice_catalog: Callable[[], tuple[tuple[str, str], ...]] | None = None,
) -> typer.Typer:
    """Build a CLI without invoking factories or selecting an installation.

    Registered callback docstrings are user-visible help; rendering and factory
    selection remain separate so help/syntax cannot start runtime work.
    """
    app = typer.Typer(
        name="jeff",
        help=(
            "Local developer assistant. Project registration and read-only Git questions. "
            "Explicit authenticated daemon; no autostart or local execution fallback."
        ),
        add_completion=False,
        no_args_is_help=True,
        rich_markup_mode=None,
    )

    @app.callback()
    def cli() -> None:
        """Register a project and ask the two supported Git metadata questions."""

    debug_app = typer.Typer(no_args_is_help=True, rich_markup_mode=None)
    app.add_typer(debug_app, name="debug", help="Inspect bounded durable request metadata.")

    # Preserve registration order, including group order in public help.
    jobs = review_commands.register(app, execution)
    latest_pytest = execution_commands.register(app, fresh_execution, cancellation, jobs=jobs)
    runtime_commands.register(app, control, diagnostics)
    project_commands.register(app, client, latest_pytest)
    history_commands.register(app, debug_app, client)
    if pty_attach is not None:
        from .pty_terminal import register_terminal_attach

        register_terminal_attach(app, pty_attach)
    if pty_start is not None or pty_review is not None:
        from .pty_terminal import register_terminal_request

        if pty_start is not None:
            register_terminal_request(app, pty_start)
        if pty_review is not None:
            register_terminal_request(app, pty_review, review=True)
    # Only bootstrap supplies the optional launcher; Typer help must never invoke it.
    if desktop is not None:

        @app.command("desktop")
        def open_desktop() -> None:
            """Open the macOS desktop console without starting the daemon."""
            raise typer.Exit(desktop())

    if voice_diagnostics is not None:
        voice_commands.register(
            app,
            voice_diagnostics,
            desktop=desktop,
            configure_voice=configure_voice,
            catalog=voice_catalog,
        )

    return app
