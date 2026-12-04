"""Desktop requests using the same application contracts as the CLI.

The proof can bind requests to its verified daemon without giving the voice
pipeline an approval or Start client.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from jeff.application.dispatch import ProjectCall, ProjectClient
from jeff.application.execution import (
    FreshExecutionCall,
    FreshExecutionClient,
    FreshExecutionReply,
)
from jeff.application.execution.pytest_report import PYTEST_RUNNER_ARGV
from jeff.application.projects import Failure, Success
from jeff.application.questions import BranchAnswer, QuestionSuccess
from jeff.application.runtime import ControlFault, RuntimeControl, control_failure
from jeff.domain.execution import AuthorityState

from .inbox import request_inbox
from .pytest_followup import SelectedPytest, followup_retry, followup_selection, followup_summary
from .session_replies import PendingReview as PendingReview
from .session_replies import ProjectAnswer as ProjectAnswer
from .voice_pipeline import VoiceScope

PYTEST_PROFILE = "pytest"
PYTEST_INPUTS = ("service.py", "test_service.py")
ReviewDecision = Literal["approve", "deny"]


@dataclass(frozen=True)
class Observation:
    """Connection capabilities and verified project scope, not job authority."""

    connected: bool
    message: str
    can_propose: bool = False
    daemon_id: UUID | None = None
    project_id: UUID | None = None
    stopped: bool = False


@dataclass(frozen=True)
class ConsoleSession:
    """Translate desktop actions into existing application client requests."""

    client: Callable[[], ProjectClient]
    control: Callable[[], RuntimeControl]
    execution: Callable[[], FreshExecutionClient] | None = None
    voice_proposal: Callable[[FreshExecutionCall, UUID], FreshExecutionReply] | None = None
    voice_review: Callable[[FreshExecutionCall, UUID], FreshExecutionReply] | None = None

    def observe(
        self,
        directory: Path | None = None,
        *,
        previous_daemon: UUID | None = None,
        previous_project: UUID | None = None,
        previous_execution: bool = False,
    ) -> Observation:
        """Authenticate and, on a new connection, re-read project scope before mutations."""
        try:
            status = self.control().status()
        except ControlFault as error:
            status = control_failure(error.code)
        if isinstance(status, Failure):
            return Observation(False, f"Disconnected — {status.error.message}")
        data = status.data
        if not data.control_ready or data.identity is None:
            return Observation(
                False,
                f"Disconnected — daemon {data.state}.",
                stopped=data.state == "stopped",
            )
        ready = data.application_ready and "ask.branch" in data.available_operations
        suffix = "" if ready else " — Git questions are not ready"
        can_propose = (
            ready
            and (self.execution is not None or self.voice_proposal is not None)
            and "execution.v1" in data.available_operations
        )
        daemon = data.identity.instance_id
        message = f"Authenticated daemon: {daemon}{suffix}"
        if directory is None or not ready:
            return Observation(ready, message, daemon_id=daemon)
        if (
            daemon == previous_daemon
            and previous_project is not None
            and can_propose == previous_execution
        ):
            return Observation(True, message, can_propose, daemon, previous_project)
        # Do not combine a status observation from one owner with scope from another.
        try:
            call = ProjectCall(operation="config", directory=directory)
            reply = self.client().execute(call)
            if reply.identity.instance_id != daemon or reply.request_id != call.request_id:
                return Observation(False, "Daemon changed during project refresh. Refresh again.")
            if not isinstance(reply.result, Success):
                return Observation(True, message + " — project not verified.", daemon_id=daemon)
            project_id = UUID(reply.result.data.project_id)
            if can_propose and self.execution is not None:
                inbox = request_inbox(
                    self.execution, directory, "watch.pending", project_id=project_id
                )
                if inbox.inbox is None or inbox.daemon_id != daemon:
                    return Observation(
                        True, message + " — execution scope not verified.", daemon_id=daemon
                    )
        except (ControlFault, OSError, ValueError):
            return Observation(False, "Could not refresh the selected project. Refresh again.")
        return Observation(True, message, can_propose, daemon, project_id)

    def propose_pytest(
        self, directory: Path, *, voice_scope: VoiceScope | None = None
    ) -> ProjectAnswer:
        """Request review of the fixed fixture inputs; never approve or launch."""
        if voice_scope is not None:
            if self.voice_proposal is None or directory != voice_scope.directory:
                return ProjectAnswer("The voice proposal scope is unavailable.")
        elif self.execution is None:
            return ProjectAnswer("Guarded execution is unavailable.")
        request_id = uuid4()
        call = FreshExecutionCall(
            operation="propose",
            directory=directory,
            request_id=request_id,
            profile_name=PYTEST_PROFILE,
            argv=(*PYTEST_RUNNER_ARGV, request_id.hex),
            paths=PYTEST_INPUTS,
        )

        def uncertain() -> ProjectAnswer:
            return ProjectAnswer(
                "Proposal outcome is unconfirmed. No retry was sent. Inspect fresh approvals "
                "with the CLI before making another request.\n\n"
                f"Request ID: {request_id}",
                refresh_needed=True,
                proposal_uncertain=True,
            )

        try:
            if voice_scope is not None:
                assert self.voice_proposal is not None
                reply = self.voice_proposal(call, voice_scope.daemon_id)
            else:
                assert self.execution is not None
                reply = self.execution().fresh(call)
        except ControlFault as error:
            failure = control_failure(error.code)
            return ProjectAnswer(f"{failure.error.message}\n\nRequest ID: {request_id}", True)
        except OSError:
            return uncertain()
        if reply.request_id != request_id or reply.operation != "propose":
            return uncertain()
        if reply.error is not None:
            refusal = reply.error.error
            if refusal.code in {"request_outcome_unknown", "execution_unconfirmed"}:
                return uncertain()
            if (
                voice_scope is not None
                and refusal.code == "runtime_ownership_unconfirmed"
                and reply.identity is not None
                and reply.identity != voice_scope.daemon_id
            ):
                return ProjectAnswer(
                    "The daemon changed before the request. No proposal was sent.",
                    refresh_needed=True,
                )
            return ProjectAnswer(f"{refusal.message}\n\nRequest ID: {request_id}")
        view = reply.view
        if (
            view is None
            or view.state != AuthorityState.PENDING
            or reply.identity is None
            or view.claim_state is not None
        ):
            return uncertain()
        if voice_scope is not None and (
            reply.identity != voice_scope.daemon_id
            or view.project_id != voice_scope.project_id
            or view.canonical_root != voice_scope.directory
        ):
            return uncertain()
        return ProjectAnswer(
            "Pending approval — nothing was approved or started.\n\n"
            f"Project: {view.canonical_root}\nProject ID: {view.project_id}\n"
            f"Approval ID: {view.approval_id}\nManifest digest: {view.manifest_digest}\n"
            f"Request ID: {request_id}",
            review=PendingReview(view, reply.identity),
        )

    def _fresh_for_review(self, call: FreshExecutionCall, daemon_id: UUID) -> FreshExecutionReply:
        if self.voice_review is not None:
            return self.voice_review(call, daemon_id)
        if self.execution is not None:
            return self.execution().fresh(call)
        raise ValueError("No client available for this review")

    def decide(self, review: PendingReview, decision: ReviewDecision) -> ProjectAnswer:
        """Submit the immutable displayed review once through the daemon's decision gate."""
        view = review.view
        if (
            self.execution is None and self.voice_review is None
        ) or view.state != AuthorityState.PENDING:
            return ProjectAnswer("There is no pending review to decide.")
        call = FreshExecutionCall(
            operation=decision,
            directory=view.canonical_root,
            request_id=uuid4(),
            approval_id=view.approval_id,
            reviewed_manifest_digest=view.manifest_digest,
        )
        reference = f"Approval ID: {view.approval_id}\nRequest ID: {call.request_id}"

        def uncertain() -> ProjectAnswer:
            return ProjectAnswer(
                "Decision outcome is unconfirmed. No retry was sent. "
                f"Inspect this approval in the CLI before taking another action.\n\n{reference}",
                refresh_needed=True,
                proposal_uncertain=True,
            )

        try:
            reply = self._fresh_for_review(call, review.daemon_id)
        except ControlFault as error:
            failure = control_failure(error.code)
            return ProjectAnswer(f"{failure.error.message}\n\n{reference}", True)
        except OSError:
            return uncertain()
        if reply.request_id != call.request_id or reply.operation != decision:
            return uncertain()
        if reply.error is not None:
            refusal = reply.error.error
            if refusal.code in {"request_outcome_unknown", "execution_unconfirmed"}:
                return uncertain()
            return ProjectAnswer(f"{refusal.message}\n\n{reference}")
        decided = reply.view
        expected = AuthorityState.APPROVED if decision == "approve" else AuthorityState.DENIED
        if (
            reply.identity != review.daemon_id
            or decided is None
            or decided.approval_id != view.approval_id
            or decided.manifest_digest != view.manifest_digest
            or decided.state != expected
            or decided.claim_state is not None
        ):
            return uncertain()
        return ProjectAnswer(
            f"{expected.value.title()} — no job was started.\n\n{reference}",
            approved_run=PendingReview(decided, review.daemon_id)
            if decision == "approve"
            else None,
        )

    def start_run(self, target: PendingReview) -> ProjectAnswer:
        """Submit Start once; a claim is not evidence of a running container."""
        view = target.view
        if (
            self.execution is None and self.voice_review is None
        ) or view.state != AuthorityState.APPROVED:
            return ProjectAnswer("There is no confirmed approval to start.")
        call = FreshExecutionCall(
            operation="start",
            directory=view.canonical_root,
            request_id=uuid4(),
            approval_id=view.approval_id,
            reviewed_manifest_digest=view.manifest_digest,
        )
        reference = (
            f"Approval ID: {view.approval_id}\nJob ID: {view.job_id}\nRequest ID: {call.request_id}"
        )
        unknown = ProjectAnswer(
            "Start outcome is unconfirmed. No retry was sent. Inspect job status.\n\n" + reference,
            proposal_uncertain=True,
        )
        try:
            reply = self._fresh_for_review(call, target.daemon_id)
        except (ControlFault, OSError):
            return unknown
        if reply.request_id != call.request_id or reply.operation != "start":
            return unknown
        if reply.error is not None:
            refusal = reply.error.error
            if refusal.code in {"request_outcome_unknown", "execution_unconfirmed"}:
                return unknown
            return ProjectAnswer(f"{refusal.message}\n\n{reference}")
        claim = reply.admission
        if (
            claim is None
            or reply.identity != target.daemon_id
            or claim.approval_id != view.approval_id
            or claim.manifest_digest != view.manifest_digest
            or claim.job_id != view.job_id
            or claim.project_id != view.project_id
            or claim.canonical_root != view.canonical_root
            or claim.replayed
            or claim.claim_state != "claimed"
        ):
            return unknown
        return ProjectAnswer(
            "Run claimed — this does not confirm the container started. "
            "Use Refresh job status.\n\n" + reference
        )

    def inspect_run(self, target: PendingReview) -> ProjectAnswer:
        """Read durable facts and any saved pytest report; never issue a mutation."""
        view = target.view
        reference = f"Approval ID: {view.approval_id}\nJob ID: {view.job_id}"
        if self.execution is None and self.voice_review is None:
            return ProjectAnswer("Guarded execution inspection is unavailable.")
        call = FreshExecutionCall(
            operation="show",
            directory=view.canonical_root,
            request_id=uuid4(),
            approval_id=view.approval_id,
        )
        try:
            state = self._fresh_for_review(call, target.daemon_id)
        except (ControlFault, OSError):
            return ProjectAnswer(f"Could not inspect the job.\n\n{reference}", True)
        if state.error is not None:
            return ProjectAnswer(f"{state.error.error.message}\n\n{reference}")
        if (
            state.view is None
            or state.view.job_id != view.job_id
            or state.view.approval_id != view.approval_id
            or state.view.project_id != view.project_id
            or state.view.canonical_root != view.canonical_root
            or state.view.manifest_digest != view.manifest_digest
        ):
            return ProjectAnswer(f"Job identity could not be confirmed.\n\n{reference}")
        facts = [
            f"Approval state: {state.view.state.value}",
            f"Claim state: {state.view.claim_state or 'not claimed'}",
            f"Execution phase: {state.execution_phase or 'not reported'}",
            f"Completion: {state.completion_state or 'not reported'}",
            reference,
        ]
        if state.stop is not None:
            facts.extend(
                (
                    f"Stop outcome: {state.stop.outcome or 'unconfirmed'}",
                    f"Cleanup verified: {state.stop.cleanup_verified}",
                )
            )
        completion = state.completion
        if completion is None:
            return ProjectAnswer("\n".join(facts))
        facts.extend(
            (
                f"Disposition: {completion.disposition}",
                f"Exit code: {completion.outcome.exit_code}",
                f"Cleanup verified: {completion.outcome.cleanup_verified}",
            )
        )
        # A recorded terminal fact can outlive the retained report or describe quarantine.
        if completion.disposition != "completed" or completion.payload_state != "retained":
            facts.append(f"Saved report not available (payload: {completion.payload_state}).")
            return ProjectAnswer("\n".join(facts))
        try:
            results = self._fresh_for_review(
                FreshExecutionCall(
                    operation="tests.results",
                    directory=view.canonical_root,
                    request_id=uuid4(),
                    job_id=view.job_id,
                ),
                target.daemon_id,
            )
        except (ControlFault, OSError):
            facts.append("Could not read the saved pytest report.")
            return ProjectAnswer("\n".join(facts))
        if (
            results.view is None
            or results.view.job_id != view.job_id
            or results.view.manifest_digest != view.manifest_digest
        ):
            facts.append("Could not confirm the saved pytest report.")
        elif results.pytest_result is None:
            facts.append("No saved pytest report was returned.")
        elif (report := results.pytest_result.report) is None:
            facts.append(f"Saved pytest report: {results.pytest_result.status}")
        else:
            facts.append(f"Pytest: {report.passed} passed, {report.failed} failed")
            for failure in report.failures:
                facts.append(
                    f"{failure.node_id} ({failure.path}:{failure.line})\n{failure.excerpt}"
                )
        return ProjectAnswer("\n".join(facts))

    def select_saved_pytest(self, scope: VoiceScope, job_id: UUID) -> ProjectAnswer:
        return followup_selection(self.voice_review, scope, job_id)

    def summarize_pytest(self, scope: VoiceScope, *, spoken: bool = False) -> ProjectAnswer:
        return followup_summary(self.client, scope, spoken=spoken)

    def request_failed_retry(self, scope: VoiceScope, selection: SelectedPytest) -> ProjectAnswer:
        return followup_retry(self.voice_review, scope, selection)

    def branch(self, directory: Path) -> ProjectAnswer:
        """Ask via the dispatcher; never read Git locally if the daemon cannot answer."""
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
