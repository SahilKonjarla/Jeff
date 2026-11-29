"""Read-only desktop actions using the same application contracts as the CLI."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from jeff.application.dispatch import ProjectCall, ProjectClient
from jeff.application.projects import Failure
from jeff.application.questions import BranchAnswer, QuestionSuccess
from jeff.application.runtime import ControlFault, RuntimeControl, control_failure


@dataclass(frozen=True)
class Observation:
    connected: bool
    message: str


@dataclass(frozen=True)
class ProjectAnswer:
    message: str
    refresh_needed: bool = False


@dataclass(frozen=True)
class ConsoleSession:
    client: Callable[[], ProjectClient]
    control: Callable[[], RuntimeControl]

    def observe(self) -> Observation:
        """Authenticate through the existing runtime status path; never start Jeff."""
        try:
            status = self.control().status()
        except ControlFault as error:
            status = control_failure(error.code)
        if isinstance(status, Failure):
            return Observation(False, f"Disconnected — {status.error.message}")
        data = status.data
        if not data.control_ready or data.identity is None:
            return Observation(
                False, f"Disconnected — daemon {data.state}. Start Jeff in the CLI, then refresh."
            )
        ready = data.application_ready and "ask.branch" in data.available_operations
        suffix = "" if ready else " — Git questions are not ready"
        return Observation(ready, f"Authenticated daemon: {data.identity.instance_id}{suffix}")

    def branch(self, directory: Path) -> ProjectAnswer:
        call = ProjectCall(operation="ask", directory=directory, question="what branch am I on?")
        try:
            reply = self.client().execute(call)
        except ControlFault as error:
            failure = control_failure(error.code)
            return ProjectAnswer(f"{failure.error.message}\n\nRequest ID: {call.request_id}", True)
        result = reply.result
        if isinstance(result, Failure):
            return ProjectAnswer(
                f"{result.error.message}\n\nRequest ID: {reply.request_id}",
                refresh_needed=reply.accepted is None,
            )
        if not isinstance(result, QuestionSuccess) or not isinstance(result.data, BranchAnswer):
            return ProjectAnswer("Jeff returned an unexpected reply. Refresh and try again.", True)
        data = result.data
        branch = data.branch
        name = branch.name or ("Detached HEAD" if branch.detached else "Unavailable")
        if branch.unborn:
            name += " (no commits yet)"
        return ProjectAnswer(
            f"Branch: {name}\nCommit: {branch.commit or 'None'}\n\n"
            f"Project: {data.root}\nProject ID: {data.project_id}\n"
            f"Request ID: {reply.request_id}\nDaemon: {reply.identity.instance_id}"
        )
