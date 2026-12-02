"""Present a local device snapshot without asking for permission or testing audio."""

import json
from collections.abc import Callable
from dataclasses import asdict

import typer

from jeff.application.voice_diagnostics import VoiceDeviceReport


def register(
    app: typer.Typer,
    inspect: Callable[[], VoiceDeviceReport],
    *,
    desktop: Callable[[], int] | None,
    configure_voice: Callable[[], int] | None,
    catalog: Callable[[], tuple[tuple[str, str], ...]] | None,
) -> None:
    """Register commands without inspecting hardware, starting Jeff, or importing Qt."""
    voice = typer.Typer(no_args_is_help=True, rich_markup_mode=None)
    app.add_typer(voice, name="voice", help="Inspect and configure local hold-to-talk speech.")

    def describe(report: VoiceDeviceReport) -> None:
        typer.echo(f"System Default input: {report.input.description}")
        typer.echo(f"System Default output: {report.output.description}")

    @voice.command("devices")
    def devices(
        json_output: bool = typer.Option(
            False, "--json", help="Print the device snapshot as JSON."
        ),
    ) -> None:
        """Report the current system default input and output."""
        report = inspect()
        if json_output:
            typer.echo(json.dumps(asdict(report)))
        else:
            describe(report)

    @voice.command("diagnose")
    def diagnose() -> None:
        """Read device defaults and this process's microphone authorization."""
        report = inspect()
        describe(report)
        permission = report.microphone_permission.value.replace("_", " ")
        typer.echo(f"Microphone permission for this CLI process: {permission}")
        typer.echo("For Jeff.app permission, check Settings → Voice in Jeff.")
        typer.echo("No audio was recorded or played. This does not test playback readiness.")

    if configure_voice is not None:

        @voice.command("configure")
        def configure() -> None:
            """Open the Jeff app on Voice settings, without arming capture."""
            raise typer.Exit(configure_voice())

    if catalog is not None:

        @voice.command("voices")
        def voices(
            json_output: bool = typer.Option(
                False, "--json", help="Print supported voices as JSON."
            ),
        ) -> None:
            """List voices supported by Jeff's pinned local model; no provider probe."""
            profiles = catalog()
            if json_output:
                typer.echo(json.dumps([{"id": value, "label": title} for title, value in profiles]))
            else:
                for title, value in profiles:
                    typer.echo(f"{value}: {title}")

    if desktop is not None:

        @app.command("listen")
        def listen(
            push_to_talk: bool = typer.Option(
                False,
                "--push-to-talk",
                help="Open Jeff for explicitly armed hold-to-talk.",
            ),
        ) -> None:
            """Open Jeff.app disarmed. Jeff does not listen in the terminal."""
            if not push_to_talk:
                raise typer.BadParameter(
                    "Use --push-to-talk. Continuous listening is not supported."
                )
            raise typer.Exit(desktop())
