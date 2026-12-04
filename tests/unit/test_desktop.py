"""Exercise the desktop client boundary without starting a daemon or Git.

Test voice's expected-daemon binding separately from normal desktop requests,
while requiring the same immutable approval digest and explicit Start.
"""

from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, get_ident
from time import monotonic, sleep
from typing import Literal
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest

from jeff.application.dispatch import DispatchReply, ProjectCall, ProjectClient
from jeff.application.execution import (
    ExecutionAdmission,
    ExecutionManifest,
    ExecutionProfile,
    FreshExecutionCall,
    FreshExecutionClient,
    FreshExecutionReply,
    FreshExecutionView,
    PreparedInputs,
    fresh_execution_failure,
)
from jeff.application.execution.guard_execution import GuardedExecutionManifest
from jeff.application.execution.pytest_report import PYTEST_RUNNER_ARGV
from jeff.application.questions import BranchAnswer, BranchData, QuestionSuccess
from jeff.application.runtime import (
    ControlSuccess,
    RuntimeControl,
    RuntimeIdentityData,
)
from jeff.application.test_summary import SummaryReference
from jeff.application.test_summary import TestSummaryAnswer as SummaryAnswer
from jeff.application.test_summary import TestSummarySuccess as SummarySuccess
from jeff.domain.execution import AuthorityState
from jeff.infrastructure.runtime_ipc.project_client import RuntimeProjectClient, fresh_for_instance
from jeff.interfaces.desktop.pytest_followup import SelectedPytest
from jeff.interfaces.desktop.review import review_summary
from jeff.interfaces.desktop.session import ConsoleSession
from jeff.interfaces.desktop.voice_pipeline import VoiceScope, spoken_test_failures


@pytest.mark.parametrize("mismatch", [None, "daemon", "job", "project"])
def test_pytest_summary_uses_bound_ask_and_rejects_stale_replies(
    tmp_path: Path, mismatch: str | None
) -> None:
    scope = VoiceScope(tmp_path, uuid4(), uuid4(), uuid4())
    client = Mock(spec=ProjectClient)
    session = ConsoleSession(lambda: client, Mock())

    def answer(call: ProjectCall) -> DispatchReply:
        assert call.operation == "ask" and call.summary_job_id == scope.summary_job_id
        assert call.summary_job_id is not None
        assert call.expected_project_id == scope.project_id and call.expected_root == tmp_path
        return DispatchReply(
            request_id=call.request_id,
            identity=RuntimeIdentityData(
                instance_id=uuid4() if mismatch == "daemon" else scope.daemon_id, pid=44
            ),
            result=SummarySuccess(
                data=SummaryAnswer(
                    project_id=str(uuid4() if mismatch == "project" else scope.project_id),
                    root=str(tmp_path),
                    observed_at=datetime.now(UTC),
                    job_id=uuid4() if mismatch == "job" else call.summary_job_id,
                    passed=1,
                    failed=1,
                    omitted_failures=0,
                    summary="One assertion failed.",
                    references=(
                        SummaryReference(
                            node_id="test_sample.py::test_one", path="test_sample.py", line=4
                        ),
                    ),
                )
            ),
        )

    client.execute.side_effect = answer
    assert "Select a saved" in session.summarize_pytest(replace(scope, summary_job_id=None)).message
    client.execute.assert_not_called()
    result = session.summarize_pytest(scope)
    spoken = session.summarize_pytest(scope, spoken=True)
    assert result.target_scope == scope and spoken.target_scope == scope
    if mismatch is None:
        assert f"Saved pytest job: {scope.summary_job_id}" in result.message
        assert "test_sample.py:4" in result.message
        assert spoken.message == "1 passed and 1 failed. One assertion failed."
    else:
        assert result.refresh_needed and spoken.refresh_needed
        assert "One assertion failed" not in result.message + spoken.message


@pytest.mark.parametrize("version", [1, 2])
def test_select_and_explicitly_request_version_two_failed_retry(
    tmp_path: Path, version: int
) -> None:
    scope = VoiceScope(tmp_path, uuid4(), uuid4())
    old_job, new_job = uuid4(), uuid4()
    saved = Mock(spec=FreshExecutionView)
    saved.job_id, saved.project_id, saved.canonical_root = old_job, scope.project_id, tmp_path
    saved.manifest = Mock(spec=GuardedExecutionManifest)
    saved.claim_state = "finished"
    pending = Mock(spec=FreshExecutionView)
    pending.job_id, pending.project_id, pending.canonical_root = new_job, scope.project_id, tmp_path
    pending.state, pending.claim_state = AuthorityState.PENDING, None
    pending.approval_id, pending.manifest_digest = uuid4(), "a" * 64
    operations = []

    def review(call: FreshExecutionCall, expected: UUID) -> FreshExecutionReply:
        assert expected == scope.daemon_id and call.job_id == old_job
        assert not call.argv and not call.paths and call.reviewed_manifest_digest is None
        operations.append(call.operation)
        reply = Mock(spec=FreshExecutionReply)
        reply.ok, reply.error, reply.identity = True, None, expected
        reply.request_id, reply.operation = call.request_id, call.operation
        reply.view = saved if call.operation == "tests.results" else pending
        reply.completion = Mock(disposition="completed", payload_state="retained")
        reply.pytest_result = Mock(
            status="available", report=Mock(version=version, failures=(object(),))
        )
        return reply

    session = ConsoleSession(Mock(), Mock(), voice_review=review)
    selected = session.select_saved_pytest(scope, old_job).selection
    assert isinstance(selected, SelectedPytest) and selected.retry_available == (version == 2)
    assert operations == ["tests.results"]
    assert session.request_failed_retry(scope, selected).review is None  # stale selection
    assert operations == ["tests.results"]
    outcome = session.request_failed_retry(replace(scope, summary_job_id=old_job), selected)
    if version == 1:
        assert outcome.review is None and operations == ["tests.results"]
    else:
        assert outcome.review is not None and outcome.review.view == pending
        assert operations == ["tests.results", "tests.retry-failed"]
        assert "Nothing was approved or started" in outcome.message


def test_scoped_proposal_refuses_replacement_daemon_before_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = RuntimeProjectClient(Mock())
    connection = Mock()
    connection.identity.instance_id = uuid4()
    monkeypatch.setattr(client, "_connect", lambda _: nullcontext(connection))
    exchange = Mock(side_effect=AssertionError("must not send to the replacement"))
    monkeypatch.setattr(client, "_exchange", exchange)
    scope = VoiceScope(tmp_path, uuid4(), uuid4())

    def propose(call: FreshExecutionCall, expected: UUID) -> FreshExecutionReply:
        return fresh_for_instance(client, call, expected)

    result = ConsoleSession(Mock(), Mock(), voice_proposal=propose).propose_pytest(
        tmp_path, voice_scope=scope
    )
    assert result.review is None and result.refresh_needed
    assert "No proposal was sent" in result.message
    exchange.assert_not_called()


def test_branch_uses_daemon_dispatch_and_displays_scope(tmp_path: Path) -> None:
    client = Mock(spec=ProjectClient)
    control = Mock(spec=RuntimeControl)
    session = ConsoleSession(lambda: client, lambda: control)
    project_id = str(uuid4())
    identity = RuntimeIdentityData(instance_id=uuid4(), pid=44)

    def reply(call: ProjectCall) -> DispatchReply:
        assert call.directory == tmp_path
        assert call.operation == "ask" and call.question == "what branch am I on?"
        return DispatchReply(
            request_id=call.request_id,
            identity=identity,
            result=QuestionSuccess(
                data=BranchAnswer(
                    project_id=project_id,
                    root=str(tmp_path),
                    observed_at=datetime.now(UTC),
                    branch=BranchData(name="main", commit="1" * 40, detached=False, unborn=False),
                )
            ),
        )

    client.execute.side_effect = reply
    answer = session.branch(tmp_path)
    request = client.execute.call_args.args[0]
    assert not answer.refresh_needed
    assert "Branch: main" in answer.message
    assert f"Project ID: {project_id}" in answer.message
    assert f"Request ID: {request.request_id}" in answer.message
    assert control.mock_calls == []


@pytest.mark.parametrize("proof", [False, True])
@pytest.mark.parametrize(
    ("decision", "refusal_code"),
    [
        (None, None),
        ("approve", None),
        ("deny", None),
        ("approve", "execution_expired"),
        ("deny", "execution_unconfirmed"),
    ],
)
def test_pytest_proposal_and_exact_decision(
    tmp_path: Path,
    decision: Literal["approve", "deny"] | None,
    refusal_code: str | None,
    proof: bool,
) -> None:
    execution = Mock(spec=FreshExecutionClient)
    session = ConsoleSession(Mock(), Mock(), lambda: execution)
    approval_id = uuid4()

    def reply(call: FreshExecutionCall) -> FreshExecutionReply:
        assert call.operation == "propose"
        assert call.directory == tmp_path and call.profile_name == "pytest"
        assert call.argv == (*PYTEST_RUNNER_ARGV, call.request_id.hex)
        assert call.paths == ("service.py", "test_service.py")
        assert call.approval_id is None and call.reviewed_manifest_digest is None
        manifest = ExecutionManifest(
            profile=ExecutionProfile(
                name="pytest",
                project_id=uuid4(),
                canonical_root=tmp_path,
                environment="development",
                engine_id="fixture",
                endpoint="unix:///private/tmp/fixture.sock",
                image_id="sha256:" + "a" * 64,
                platform="linux/arm64",
                toolchain="pytest",
                executable=PYTEST_RUNNER_ARGV[0],
            ),
            argv=call.argv,
            inputs=PreparedInputs(),
        )
        return FreshExecutionReply(
            request_id=call.request_id,
            operation="propose",
            identity=uuid4(),
            ok=True,
            view=FreshExecutionView(
                proposal_id=uuid4(),
                approval_id=approval_id,
                job_id=uuid4(),
                project_id=manifest.profile.project_id,
                canonical_root=tmp_path,
                manifest=manifest,
                manifest_digest=manifest.fingerprint,
                state=AuthorityState.PENDING,
                created_at_ms=1,
                expires_at_ms=2,
            ),
        )

    execution.fresh.side_effect = reply
    answer = session.propose_pytest(tmp_path)
    assert execution.fresh.call_count == 1
    assert f"Approval ID: {approval_id}" in answer.message
    assert "nothing was approved or started" in answer.message
    assert not answer.proposal_uncertain
    review = answer.review
    assert review is not None
    assert review.view.manifest_digest in review_summary(review.view)
    assert "Target: Docker" in review_summary(review.view)

    def scoped_review(call: FreshExecutionCall, instance: UUID) -> FreshExecutionReply:
        assert instance == review.daemon_id
        return execution.fresh(call)  # type: ignore[no-any-return]

    if proof:
        session = ConsoleSession(Mock(), Mock(), voice_review=scoped_review)
    if decision is None:
        scope = VoiceScope(tmp_path, review.view.project_id, review.daemon_id)

        def bound_propose(call: FreshExecutionCall, instance: UUID) -> FreshExecutionReply:
            assert instance == scope.daemon_id
            return reply(call).model_copy(
                update={
                    "identity": scope.daemon_id,
                    "view": review.view,
                }
            )

        voice = ConsoleSession(Mock(), Mock(), voice_proposal=bound_propose)
        assert voice.propose_pytest(tmp_path, voice_scope=scope).review is not None
        changed = VoiceScope(tmp_path, uuid4(), review.daemon_id)
        result = voice.propose_pytest(tmp_path, voice_scope=changed)
        assert result.proposal_uncertain and result.review is None
        if proof:

            def results(call: FreshExecutionCall) -> FreshExecutionReply:
                assert call.operation == "tests.results" and call.job_id == review.view.job_id
                return FreshExecutionReply.model_validate(
                    {
                        "request_id": call.request_id,
                        "operation": call.operation,
                        "identity": scope.daemon_id,
                        "ok": True,
                        "view": review.view.model_copy(
                            update={
                                "state": AuthorityState.CONSUMED,
                                "claim_state": "finished",
                            }
                        ),
                        "completion_state": "recorded",
                        "completion": {
                            "disposition": "completed",
                            "outcome": {"exit_code": 1, "cleanup_verified": True},
                            "output_facts": {
                                "policy": "guarded_output_v1",
                                "retention_limit": 1,
                                "retained_bytes": 0,
                                "stdout_source_bytes": 0,
                                "stderr_source_bytes": 0,
                                "stdout_eof": True,
                                "stderr_eof": True,
                                "aborted": False,
                                "truncated": False,
                                "guard_reason": "none",
                            },
                            "payload_state": "retained",
                            "recorded_at_ms": 5,
                        },
                        "pytest_result": {
                            "status": "available",
                            "report": {
                                "version": 1,
                                "run_token": "0" * 32,
                                "passed": 1,
                                "failed": 1,
                                "exit_status": 1,
                                "failures": [
                                    {
                                        "node_id": (
                                            "test_service.py::test_expected[synthetic parameter]"
                                        ),
                                        "path": "test_service.py",
                                        "line": 1,
                                        "excerpt": "never speak this",
                                    }
                                ],
                            },
                        },
                    }
                )

            execution.fresh.side_effect = results
            assert spoken_test_failures(scoped_review, scope, review.view) == (
                "1 failed and 1 passed. Failed tests include test_expected."
            )
        return

    expected = AuthorityState.APPROVED if decision == "approve" else AuthorityState.DENIED

    def decide(call: FreshExecutionCall) -> FreshExecutionReply:
        assert call.operation == decision
        assert call.directory == review.view.canonical_root
        assert call.approval_id == approval_id
        assert call.reviewed_manifest_digest == review.view.manifest_digest
        assert not call.argv and not call.paths
        if refusal_code:
            return FreshExecutionReply(
                operation=decision,
                request_id=call.request_id,
                identity=review.daemon_id,
                ok=False,
                error=fresh_execution_failure(refusal_code),
            )
        return FreshExecutionReply(
            operation=decision,
            request_id=call.request_id,
            identity=review.daemon_id,
            ok=True,
            view=review.view.model_copy(update={"state": expected}),
        )

    execution.fresh.side_effect = decide
    result = session.decide(review, decision)
    assert execution.fresh.call_count == 2
    assert result.review is None
    if refusal_code == "execution_unconfirmed":
        assert result.proposal_uncertain
        assert "No retry was sent" in result.message
    elif refusal_code == "execution_expired":
        assert "expired or was invalidated" in result.message
    else:
        assert f"{expected.value.title()} — no job was started" in result.message
    if refusal_code is not None or decision == "deny":
        assert result.approved_run is None
        return

    # Only the explicit Start below can consume the result of a confirmed approval.
    target = result.approved_run
    assert target is not None

    def start(call: FreshExecutionCall) -> FreshExecutionReply:
        assert call.operation == "start"
        assert call.approval_id == approval_id
        assert call.reviewed_manifest_digest == review.view.manifest_digest
        return FreshExecutionReply(
            request_id=call.request_id,
            operation="start",
            identity=review.daemon_id,
            ok=True,
            admission=ExecutionAdmission(
                request_id=call.request_id,
                project_id=review.view.project_id,
                canonical_root=review.view.canonical_root,
                approval_id=approval_id,
                job_id=review.view.job_id,
                manifest_digest=review.view.manifest_digest,
                claim_state="claimed",
                replayed=False,
            ),
        )

    execution.fresh.side_effect = start
    started = session.start_run(target)
    assert execution.fresh.call_count == 3
    assert "does not confirm the container started" in started.message

    def inspect(call: FreshExecutionCall) -> FreshExecutionReply:
        assert call.operation == "show"
        assert call.approval_id == approval_id and call.reviewed_manifest_digest is None
        return FreshExecutionReply(
            request_id=call.request_id,
            operation="show",
            identity=review.daemon_id,
            ok=True,
            view=target.view.model_copy(
                update={"state": AuthorityState.CONSUMED, "claim_state": "claimed"}
            ),
            completion_state="claim_only",
        )

    execution.fresh.side_effect = inspect
    assert "Completion: claim_only" in session.inspect_run(target).message
    assert execution.fresh.call_count == 4

    execution.fresh.side_effect = OSError
    unconfirmed = session.start_run(target)
    assert unconfirmed.proposal_uncertain
    assert "No retry was sent" in unconfirmed.message
    assert execution.fresh.call_count == 5


def test_unconfirmed_proposal_is_not_retried(tmp_path: Path) -> None:
    execution = Mock(spec=FreshExecutionClient)
    session = ConsoleSession(Mock(), Mock(), lambda: execution)

    def refused(call: FreshExecutionCall) -> FreshExecutionReply:
        return FreshExecutionReply(
            request_id=call.request_id,
            operation="propose",
            ok=False,
            error=fresh_execution_failure("execution_unconfirmed"),
        )

    execution.fresh.side_effect = refused
    answer = session.propose_pytest(tmp_path)
    assert execution.fresh.call_count == 1
    assert answer.proposal_uncertain and answer.refresh_needed
    assert "No retry was sent" in answer.message


def test_qt_checks_connection_off_thread_and_disables_ask_when_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    from jeff.interfaces.desktop.window import ConsoleWindow

    app = widgets.QApplication.instance() or widgets.QApplication([])
    control = Mock(spec=RuntimeControl)
    client = Mock(spec=ProjectClient)
    check_thread: list[int] = []
    completed = Event()

    def stopped() -> ControlSuccess:
        check_thread.append(get_ident())
        completed.set()
        return ControlSuccess.model_validate({"data": {"state": "stopped"}})

    control.status.side_effect = stopped
    window = ConsoleWindow(ConsoleSession(lambda: client, lambda: control))
    try:
        assert completed.wait(2)
        deadline = monotonic() + 2
        while window.pending is not None and monotonic() < deadline:
            app.processEvents()
            sleep(0.01)
        assert window.pending is None
        assert check_thread and check_thread[0] != get_ident()
        assert "Disconnected" in window.connection.text()
        assert not window.ask.isEnabled()
        assert not window.request_tests.isEnabled()
        assert not window.review_proposal.isEnabled()
        assert not window.start_tests.isEnabled()
        assert not window.inspect_job.isEnabled()
        tabs = window.workspace.tabs
        assert [tabs.tabText(i) for i in range(tabs.count())] == ["Console", "Jobs", "Inbox"]
        tabs.setCurrentIndex(2)
        assert tabs.currentWidget() is window.workspace.inbox_page
        assert window.inbox_panel is None  # Disconnected navigation doesn't query the inbox.
        tabs.setCurrentIndex(0)
        assert tabs.currentIndex() == 0
        from jeff.interfaces.desktop.icons import jeff_icon

        app_icon, tray_icon = jeff_icon("app"), jeff_icon("tray")
        assert not app_icon.pixmap(24, 24).isNull() and not app_icon.isMask()
        assert not tray_icon.pixmap(24, 24).isNull() and tray_icon.isMask()
        client.execute.assert_not_called()
        control.start.assert_not_called()
        control.stop.assert_not_called()
    finally:
        window.dispose()
        window.window.close()
