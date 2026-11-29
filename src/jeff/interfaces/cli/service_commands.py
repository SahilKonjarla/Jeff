"""Explicit propose, approve, and apply CLI for project service lifecycle."""

from collections.abc import Callable
from pathlib import Path
from uuid import UUID

import typer

from jeff.application.compose_service_commands import ServiceCommand, ServiceCommandSuccess
from jeff.application.dispatch import ProjectCall, ProjectClient
from jeff.application.projects import Failure
from jeff.application.runtime import ControlFault

from .invocation import invoke


def _executor(client: Callable[[], ProjectClient]) -> Callable[..., None]:
    def execute(operation: str, json_output: bool, **fields: str | UUID | bool) -> None:
        def dispatch(directory: Path) -> ServiceCommandSuccess | Failure:
            call = ProjectCall(
                operation="service.lifecycle",
                directory=directory,
                service_command=ServiceCommand.model_validate({"operation": operation, **fields}),
            )
            reply = client().execute(call)
            if reply.accepted is None:
                typer.echo(f"Request: {call.request_id}", err=True)
            if not isinstance(reply.result, (ServiceCommandSuccess, Failure)):
                raise ControlFault("runtime_protocol_error")
            return reply.result

        invoke(dispatch, json_output)

    return execute


def register(docker_app: typer.Typer, client: Callable[[], ProjectClient]) -> None:
    app = typer.Typer(no_args_is_help=True, rich_markup_mode=None)
    docker_app.add_typer(app, name="service", help="Review and apply declared service actions.")
    execute = _executor(client)

    @app.command("propose-start")
    def propose_start(service: str, json_output: bool = typer.Option(False, "--json")) -> None:
        """Review the exact declared start without starting anything."""
        execute("propose-start", json_output, service=service)

    @app.command("propose-stop")
    def propose_stop(start_job_id: UUID, json_output: bool = typer.Option(False, "--json")) -> None:
        """Review a stop for the original start job's exact resources."""
        execute("propose-stop", json_output, start_job_id=start_job_id)

    @app.command("propose-restart")
    def propose_restart(
        start_job_id: UUID, json_output: bool = typer.Option(False, "--json")
    ) -> None:
        """Review an in-place restart of the original running container."""
        execute("propose-restart", json_output, start_job_id=start_job_id)

    @app.command("propose-build")
    def propose_build(
        service: str,
        no_cache: bool = typer.Option(False, "--no-cache"),
        json_output: bool = typer.Option(False, "--json"),
    ) -> None:
        """Review one offline fixture build with the configured VM worker."""
        execute("propose-build", json_output, service=service, no_cache=no_cache)

    @app.command("propose-pull")
    def propose_pull(service: str, json_output: bool = typer.Option(False, "--json")) -> None:
        """Review acquisition of the exact configured registry digest."""
        execute("propose-pull", json_output, service=service)

    @app.command("propose-remove")
    def propose_remove(
        start_job_id: UUID, json_output: bool = typer.Option(False, "--json")
    ) -> None:
        """Review removal of the confirmed stopped container and its empty network."""
        execute("propose-remove", json_output, start_job_id=start_job_id)

    @app.command("approve")
    def approve(
        approval_id: UUID,
        digest: str = typer.Option(..., "--digest"),
        json_output: bool = typer.Option(False, "--json"),
    ) -> None:
        """Approve exactly the reviewed digest without running the action."""
        execute("approve", json_output, approval_id=approval_id, digest=digest)

    @app.command("apply")
    def apply(
        approval_id: UUID,
        digest: str = typer.Option(..., "--digest"),
        json_output: bool = typer.Option(False, "--json"),
    ) -> None:
        """Apply a fresh approval once. Never replay an uncertain result."""
        execute("apply", json_output, approval_id=approval_id, digest=digest)


def register_project(root: typer.Typer, client: Callable[[], ProjectClient]) -> None:
    app = typer.Typer(no_args_is_help=True, rich_markup_mode=None)
    root.add_typer(app, name="project", help="Review and apply the declared fixture workflow.")
    execute = _executor(client)

    @app.command("up")
    def up(json_output: bool = typer.Option(False, "--json")) -> None:
        """Propose starting the declared api fixture; never pull or build."""
        execute("propose-start", json_output, service="api")

    @app.command("down")
    def down(
        start_job_id: UUID,
        remove: bool = typer.Option(
            False, "--remove", help="Propose removal after a confirmed stop."
        ),
        json_output: bool = typer.Option(False, "--json"),
    ) -> None:
        """Propose a stop, or separately propose removal of a confirmed stopped fixture."""
        execute(
            "propose-remove" if remove else "propose-stop", json_output, start_job_id=start_job_id
        )

    @app.command("approve")
    def approve(
        approval_id: UUID,
        digest: str = typer.Option(..., "--digest"),
        json_output: bool = typer.Option(False, "--json"),
    ) -> None:
        """Approve the exact reviewed service digest without running it."""
        execute("approve", json_output, approval_id=approval_id, digest=digest)

    @app.command("apply")
    def apply(
        approval_id: UUID,
        digest: str = typer.Option(..., "--digest"),
        json_output: bool = typer.Option(False, "--json"),
    ) -> None:
        """Apply a reviewed start, stop or removal; check readiness after start."""
        execute("apply", json_output, approval_id=approval_id, digest=digest, project_workflow=True)
