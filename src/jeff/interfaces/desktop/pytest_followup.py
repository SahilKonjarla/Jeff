"""Translate scoped saved-report follow-ups without choosing jobs or granting authority."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from jeff.application.dispatch import ProjectCall, ProjectClient
from jeff.application.execution import FreshExecutionCall, FreshExecutionReply, FreshExecutionView
from jeff.application.execution.guard_execution import GuardedExecutionManifest
from jeff.application.projects import Failure
from jeff.application.runtime import ControlFault
from jeff.application.test_summary import TestSummarySuccess
from jeff.domain.execution import AuthorityState

from .session_replies import PendingReview, ProjectAnswer
from .voice_pipeline import VoiceScope

ScopedReview = Callable[[FreshExecutionCall, UUID], FreshExecutionReply]


@dataclass(frozen=True)
class SelectedPytest:
    """Transient referent, not a review; invalidate it on connection or scope changes."""

    scope: VoiceScope
    view: FreshExecutionView
    retry_available: bool

    @property
    def job_id(self) -> UUID:
        return self.view.job_id


def inspect_selection(
    request: ScopedReview, scope: VoiceScope, job_id: UUID
) -> SelectedPytest | None:
    call = FreshExecutionCall(
        operation="tests.results", directory=scope.directory, request_id=uuid4(), job_id=job_id
    )
    reply = request(call, scope.daemon_id)
    view, saved, completion = reply.view, reply.pytest_result, reply.completion
    if (
        not reply.ok
        or reply.request_id != call.request_id
        or reply.identity != scope.daemon_id
        or reply.operation != call.operation
        or view is None
        or (view.job_id, view.project_id, view.canonical_root)
        != (job_id, scope.project_id, scope.directory)
        or saved is None
        or saved.report is None
        or saved.status != "available"
        or completion is None
        or completion.disposition != "completed"
        or completion.payload_state != "retained"
    ):
        return None
    eligible = (
        view.claim_state == "finished"
        and isinstance(view.manifest, GuardedExecutionManifest)
        and saved.report.version == 2
        and bool(saved.report.failures)
    )
    return SelectedPytest(scope, view, eligible)


def summarize_selection(
    client: ProjectClient, scope: VoiceScope, job_id: UUID
) -> TestSummarySuccess | Failure | None:
    call = ProjectCall(
        operation="ask",
        directory=scope.directory,
        expected_root=scope.directory,
        expected_project_id=scope.project_id,
        question="summarize these test failures",
        summary_job_id=job_id,
    )
    try:
        reply = client.execute(call)
    except (ControlFault, OSError):
        return None
    if reply.identity.instance_id != scope.daemon_id or reply.request_id != call.request_id:
        return None
    result = reply.result
    if isinstance(result, Failure):
        return result if reply.accepted is not None else None
    if not isinstance(result, TestSummarySuccess) or (
        result.data.job_id,
        result.data.project_id,
        Path(result.data.root),
    ) != (job_id, str(scope.project_id), scope.directory):
        return None
    return result


def request_retry(request: ScopedReview, selection: SelectedPytest) -> FreshExecutionReply | None:
    """Explicit clicks only; the coordinator revalidates retained facts and exact inputs."""
    if not selection.retry_available:
        return None
    scope = selection.scope
    call = FreshExecutionCall(
        operation="tests.retry-failed",
        directory=scope.directory,
        request_id=uuid4(),
        job_id=selection.job_id,
    )
    reply = request(call, scope.daemon_id)
    if (
        reply.request_id != call.request_id
        or reply.identity != scope.daemon_id
        or reply.operation != call.operation
    ):
        return None
    view = reply.view
    if reply.ok and (
        view is None
        or view.job_id == selection.job_id
        or view.project_id != scope.project_id
        or view.canonical_root != scope.directory
        or view.state is not AuthorityState.PENDING
        or view.claim_state is not None
    ):
        return None
    return reply


def followup_selection(
    request: ScopedReview | None, scope: VoiceScope, job_id: UUID
) -> ProjectAnswer:
    if request is None:
        return ProjectAnswer("Saved pytest inspection is unavailable.", target_scope=scope)
    try:
        selection = inspect_selection(request, scope, job_id)
    except (ControlFault, OSError):
        return ProjectAnswer("Could not verify the saved job.", True, target_scope=scope)
    if selection is None:
        return ProjectAnswer(
            "No available saved report for that job in this project.", target_scope=scope
        )
    return ProjectAnswer(
        f"Selected saved pytest job: {job_id}", selection=selection, target_scope=scope
    )


def followup_summary(
    client: Callable[[], ProjectClient], scope: VoiceScope, *, spoken: bool = False
) -> ProjectAnswer:
    job_id = scope.summary_job_id
    if job_id is None:
        return ProjectAnswer("Select a saved pytest job first.", target_scope=scope)
    try:
        result = summarize_selection(client(), scope, job_id)
    except (ControlFault, OSError):
        result = None
    if result is None:
        return ProjectAnswer(
            "Summary scope could not be confirmed. Refresh the connection.",
            True,
            target_scope=scope,
        )
    if isinstance(result, Failure):
        return ProjectAnswer(result.error.message, target_scope=scope)
    data = result.data
    if spoken:
        return ProjectAnswer(
            f"{data.passed} passed and {data.failed} failed. {data.summary}", target_scope=scope
        )
    parts = [f"Saved pytest job: {job_id}", f"{data.passed} passed, {data.failed} failed"]
    parts.extend(f"{ref.path}:{ref.line} {ref.node_id}" for ref in data.references)
    if data.omitted_failures:
        parts.append(f"Additional failures omitted: {data.omitted_failures}")
    parts.extend(("", f"Local model summary ({data.model}): {data.summary}"))
    return ProjectAnswer("\n".join(parts), target_scope=scope)


def followup_retry(
    request: ScopedReview | None, scope: VoiceScope, selection: SelectedPytest
) -> ProjectAnswer:
    if (
        request is None
        or not selection.retry_available
        or selection.job_id != scope.summary_job_id
        or (selection.scope.directory, selection.scope.project_id, selection.scope.daemon_id)
        != (scope.directory, scope.project_id, scope.daemon_id)
    ):
        return ProjectAnswer("The saved retry target is no longer eligible.", target_scope=scope)
    unknown = ProjectAnswer(
        "Retry proposal outcome is unconfirmed. No request was repeated. Inspect pending "
        "approvals before requesting again.",
        True,
        True,
        target_scope=scope,
    )
    try:
        reply = request_retry(request, selection)
    except (ControlFault, OSError):
        return unknown
    if reply is None:
        return unknown
    if reply.error is not None:
        error = reply.error.error
        if error.code in {"request_outcome_unknown", "execution_unconfirmed"}:
            return unknown
        return ProjectAnswer(error.message, target_scope=scope)
    if reply.view is None:
        return unknown
    view = reply.view
    return ProjectAnswer(
        f"Retry proposed from job {selection.job_id}. Nothing was approved or started.\n\n"
        f"Approval ID: {view.approval_id}\nManifest digest: {view.manifest_digest}",
        review=PendingReview(view, scope.daemon_id),
        target_scope=scope,
    )
