"""Connected macOS console; all client I/O runs outside the Qt event loop.

Connection changes invalidate voice scope and pending review controls. The proof
reuses the same explicit proposal, approval, and Start workflow.
"""

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from uuid import UUID

from PySide6 import QtCore, QtWidgets  # type: ignore[import-not-found,unused-ignore]

from jeff.application.dispatch import ProjectClient
from jeff.application.execution import FreshExecutionCall, FreshExecutionClient, FreshExecutionReply
from jeff.application.execution.watch import JobNotification
from jeff.application.projects import Failure
from jeff.application.runtime import ControlSuccess, RuntimeControl

from .icons import jeff_icon
from .inbox import InboxResult
from .inbox_window import build_inbox
from .lifecycle import DesktopControls
from .log_follow import LogFollow
from .log_window import build_job_logs
from .notification_poll import NotificationPoll
from .pytest_followup import SelectedPytest
from .review import review_summary
from .review_window import choose_review
from .session import (
    PYTEST_INPUTS,
    PYTEST_PROFILE,
    ConsoleSession,
    Observation,
    PendingReview,
    ProjectAnswer,
)
from .voice_controls import UNAVAILABLE_VOICE_DEVICES, VoiceControls, VoiceDevices
from .voice_pipeline import VoicePipeline, VoiceScope, VoiceTestIntent, spoken_test_failures
from .voice_preview import NO_LIVE_OPTIONS, VoiceLiveOptions
from .workspace import Workspace


class ConsoleWindow:
    """Render one manually selected project and allow one in-flight client call."""

    def __init__(
        self,
        session: ConsoleSession,
        start_runtime: Callable[[str], ControlSuccess | Failure] | None = None,
        *,
        voice_pipeline: VoicePipeline | None = None,
        notification_read: Callable[[Path], InboxResult] | None = None,
        spoken_notifications: bool = False,
        voice_settings: Callable[[QtWidgets.QVBoxLayout], None] = lambda _: None,
        voice_devices: VoiceDevices = UNAVAILABLE_VOICE_DEVICES,
        voice_live: VoiceLiveOptions = NO_LIVE_OPTIONS,
    ) -> None:
        self.session = session
        self.daemon_stopped = False
        self.project: Path | None = None
        self.connected = False
        self.daemon_id: UUID | None = None
        self.project_id: UUID | None = None
        self.can_propose = False
        self.proposal_uncertain = False
        self.review: PendingReview | None = None
        self.approved_run: PendingReview | None = None
        self.job_target: PendingReview | None = None
        self.pytest_selection: SelectedPytest | None = None
        self.pending: Future[Observation | ProjectAnswer] | None = None
        self.pending_job = False
        self.inbox_panel: tuple[QtWidgets.QWidget, Callable[[], None]] | None = None
        self.inbox_job: UUID | None = None
        self.log_panel: tuple[QtWidgets.QWidget, Callable[[], None]] | None = None
        # The console and viewers share one worker; Qt callbacks never wait for socket I/O.
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jeff-desktop")
        self.window = QtWidgets.QWidget()
        self.workspace = Workspace(self.window)
        layout = self.workspace.root

        self.connection = QtWidgets.QLabel("Checking daemon connection…")
        self.connection.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.connection.setWordWrap(True)
        self.refresh = QtWidgets.QPushButton("Refresh connection")
        self.refresh.clicked.connect(self.refresh_connection)
        layout.addLayout(self._row(self.connection, self.refresh))

        self.selected = QtWidgets.QLabel("No project selected")
        self.selected.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.selected.setWordWrap(True)
        self.choose = QtWidgets.QPushButton("Choose project…")
        self.choose.clicked.connect(self.choose_project)
        layout.addLayout(self._row(self.selected, self.choose))

        self.ask = QtWidgets.QPushButton("What branch am I on?")
        self.ask.clicked.connect(self.ask_branch)
        self.workspace.console.addWidget(self.ask)
        self.summary_selection = QtWidgets.QLabel("No saved pytest job selected.")
        self.summary_selection.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.summary_selection.setWordWrap(True)
        self.workspace.console.addWidget(self.summary_selection)
        followup = QtWidgets.QHBoxLayout()
        self.select_saved_job = QtWidgets.QPushButton("Select saved pytest job…")
        self.select_saved_job.clicked.connect(self.select_summary_job)
        followup.addWidget(self.select_saved_job)
        self.ask_summary = QtWidgets.QPushButton("Summarize these test failures")
        self.ask_summary.clicked.connect(self.ask_pytest_summary)
        followup.addWidget(self.ask_summary)
        self.retry_failed = QtWidgets.QPushButton("Request failed-test retry")
        self.retry_failed.setToolTip(
            "Request review for the selected report; does not approve or start."
        )
        self.retry_failed.clicked.connect(self.retry_selected_pytest)
        followup.addWidget(self.retry_failed)
        self.workspace.console.addLayout(followup)
        summary_available = (
            self.session.execution is not None and self.session.voice_review is not None
        )
        for control in (
            self.summary_selection,
            self.select_saved_job,
            self.ask_summary,
            self.retry_failed,
        ):
            control.setVisible(summary_available)
        actions = QtWidgets.QHBoxLayout()
        self.request_tests = QtWidgets.QPushButton("Request pytest run…")
        self.request_tests.clicked.connect(self.request_pytest)
        actions.addWidget(self.request_tests)
        self.review_proposal = QtWidgets.QPushButton("Review proposal…")
        self.review_proposal.clicked.connect(self.open_review)
        actions.addWidget(self.review_proposal)
        self.start_tests = QtWidgets.QPushButton("Start approved run…")
        self.start_tests.clicked.connect(self.start_pytest)
        actions.addWidget(self.start_tests)
        self.workspace.jobs.addLayout(actions)
        job_actions = QtWidgets.QHBoxLayout()
        self.inspect_job = QtWidgets.QPushButton("Refresh job status")
        self.inspect_job.clicked.connect(self.inspect_pytest)
        job_actions.addWidget(self.inspect_job)
        self.follow_logs = QtWidgets.QPushButton("Follow job logs…")
        self.follow_logs.clicked.connect(self.open_logs)
        job_actions.addWidget(self.follow_logs)
        self.workspace.jobs.addLayout(job_actions)
        spoken_notifications = spoken_notifications or notification_read is not None
        self.notification_poll = NotificationPoll(
            self.window,
            self.worker,
            self.session.execution,
            lambda: self.project if self.connected and self.project_id is not None else None,
            read=notification_read,
            spoken=self._speak_notice if spoken_notifications else None,
        )
        layout.addWidget(self.notification_poll.quiet)
        self.voice = VoiceControls(
            self.window,
            lambda: self.lifecycle.shortcut,
            register=voice_devices.register,
            capture=voice_devices.capture,
            input_problem=voice_devices.input_problem,
            pipeline=voice_pipeline,
            scope=self.voice_scope,
            propose=self.request_voice_pytest if self.session.voice_proposal is not None else None,
            select_failures=self.failure_lookup if self.session.voice_review is not None else None,
            select_summary=self.summary_lookup if summary_available else None,
            quiet=self.notification_poll.quiet.isChecked,
            spoken_notifications=spoken_notifications,
            live=voice_live,
        )
        self.voice.spoken.toggled.connect(self.notification_poll.reset)
        self.notification_poll.quiet.toggled.connect(self.voice.mute_notification_if_needed)
        self.workspace.console.addWidget(self.voice)

        def configure_voice(layout: QtWidgets.QVBoxLayout) -> None:
            self.voice.add_settings(layout)
            voice_settings(layout)

        self.lifecycle = DesktopControls(
            self.window,
            self.notification_poll.alerts.tray,
            self.notification_poll.quiet,
            start_runtime,
            self.session.control,
            self.submit,
            self.choose_project,
            lambda: self.voice.disarm("Settings opened. Arm again to use the mic."),
            configure_voice,
            register_shortcut=voice_devices.register,
        )
        self.voice.microphone_activity_changed.connect(self.lifecycle.update_microphone_activity)
        layout.addLayout(self.lifecycle.row)
        self.stale = QtWidgets.QLabel(
            "Stale — these results were not refreshed on this connection."
        )
        self.stale.setWordWrap(True)
        self.stale.hide()
        self.workspace.console.addWidget(self.stale)
        self.answer = QtWidgets.QPlainTextEdit()
        self.answer.setReadOnly(True)
        self.answer.setPlaceholderText("Select a project and ask Jeff about its Git branch.")
        self.workspace.console.addWidget(self.answer, 1)
        self.job_stale = QtWidgets.QLabel(self.stale.text())
        self.job_stale.setWordWrap(True)
        self.job_stale.hide()
        self.workspace.jobs.addWidget(self.job_stale)
        self.job_answer = QtWidgets.QPlainTextEdit()
        self.job_answer.setReadOnly(True)
        self.job_answer.setPlaceholderText(
            "Request, review, and start a pytest run to see results."
        )
        self.job_split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)
        self.job_split.addWidget(self.job_answer)
        self.workspace.jobs.addWidget(self.job_split, 1)
        self.inbox_hint = QtWidgets.QLabel("Select a project and connect to Jeff to see its inbox.")
        self.inbox_hint.setWordWrap(True)
        self.workspace.inbox.addWidget(self.inbox_hint)
        layout.addWidget(self.workspace.tabs, 1)
        self.workspace.tabs.currentChanged.connect(self.sync_inbox)
        self.timer = QtCore.QTimer(self.window)
        self.timer.setInterval(35)
        self.timer.timeout.connect(self.collect)
        self.health_timer = QtCore.QTimer(self.window)
        self.health_timer.setInterval(2500)
        self.health_timer.timeout.connect(self.check_connection)
        self.health_timer.start()
        self.refresh_connection()

    @staticmethod
    def _row(label: QtWidgets.QLabel, button: QtWidgets.QPushButton) -> QtWidgets.QHBoxLayout:
        row = QtWidgets.QHBoxLayout()
        row.addWidget(label, 1)
        row.addWidget(button)
        return row

    def _speak_notice(self, result: InboxResult, notice: JobNotification) -> None:
        self.voice.speak_completion(result, notice)

    def voice_scope(self) -> VoiceScope | None:
        if self.connected and self.project and self.project_id and self.daemon_id:
            base = VoiceScope(self.project, self.project_id, self.daemon_id)
            selected = self.pytest_selection
            if selected is not None and selected.scope == base:
                return replace(base, summary_job_id=selected.job_id)
            return base
        return None

    def sync_buttons(self) -> None:
        idle = self.pending is None
        self.refresh.setEnabled(idle)
        self.choose.setEnabled(idle)
        self.lifecycle.sync(
            idle=idle,
            stopped=self.daemon_stopped,
            running=self.daemon_id is not None and not self.daemon_stopped,
        )
        voice_ready = self.connected and self.project_id is not None
        self.voice.set_ready(voice_ready)
        project_ready = idle and voice_ready
        proposal_ready = project_ready and self.can_propose and not self.proposal_uncertain
        self.voice.set_proposal_available(
            proposal_ready and self.session.voice_proposal is not None
        )
        self.ask.setEnabled(project_ready)
        scope = self.voice_scope()
        selected_job = scope.summary_job_id if scope is not None else None
        self.select_saved_job.setEnabled(
            project_ready
            and self.session.execution is not None
            and self.session.voice_review is not None
        )
        self.ask_summary.setEnabled(project_ready and selected_job is not None)
        self.retry_failed.setEnabled(
            proposal_ready
            and selected_job is not None
            and self.pytest_selection is not None
            and self.pytest_selection.retry_available
            and self.session.execution is not None
            and self.session.voice_review is not None
        )
        self.summary_selection.setText(
            f"Selected saved pytest job: {selected_job}"
            if selected_job is not None
            else "No saved pytest job selected."
        )
        has_execution = self.session.execution is not None
        can_review = has_execution or self.session.voice_review is not None
        self.review_proposal.setEnabled(
            project_ready and can_review and self.can_propose and self.review is not None
        )
        self.request_tests.setEnabled(proposal_ready and has_execution)
        self.start_tests.setEnabled(
            project_ready
            and can_review
            and self.can_propose
            and self.approved_run is not None
            and not self.proposal_uncertain
        )
        self.inspect_job.setEnabled(project_ready and can_review and self.job_target is not None)
        self.follow_logs.setEnabled(
            project_ready and self.job_target is not None and self.session.execution is not None
        )
        self.sync_inbox()
        if self.proposal_uncertain:
            self.request_tests.setToolTip(
                "Inspect existing proposals in the CLI before requesting again."
            )
        elif not self.can_propose:
            self.request_tests.setToolTip("Requires a daemon with guarded execution enabled.")
        else:
            self.request_tests.setToolTip(
                "Create a proposal only; does not approve or start a job."
            )

    def choose_project(self) -> None:
        if self.pending is not None:
            return
        chosen = QtWidgets.QFileDialog.getExistingDirectory(
            self.window, "Choose registered project"
        )
        if chosen:
            self.project = Path(chosen)
            self.notification_poll.reset()
            self.review = None
            self.approved_run = None
            self.job_target = None
            self.close_logs()
            self.selected.setText(chosen)
            self.answer.clear()
            self.job_answer.clear()
            self.stale.hide()
            self.job_stale.hide()
            self.refresh_connection()

    def mark_connection_stale(self) -> None:
        """Keep prior text labeled stale, but drop controls tied to the old connection."""
        self.voice.set_ready(False)
        self.connected = False
        self.daemon_stopped = False
        self.daemon_id = None
        self.project_id = None
        self.can_propose = False
        self.notification_poll.reset()
        self.review = None
        self.approved_run = None
        self.pytest_selection = None
        self.stale.setVisible(bool(self.answer.toPlainText()))
        self.job_stale.setVisible(bool(self.job_answer.toPlainText()))
        self.close_inbox()

    def refresh_connection(self) -> None:
        if self.pending is None:
            directory = self.project
            self.connection.setText("Checking daemon connection…")
            self.mark_connection_stale()
            self.submit(lambda: self.session.observe(directory))

    def check_connection(self) -> None:
        if self.pending is not None or QtWidgets.QApplication.activeModalWidget() is not None:
            return
        directory, daemon, project = self.project, self.daemon_id, self.project_id
        execution = self.can_propose
        self.submit(
            lambda: self.session.observe(
                directory,
                previous_daemon=daemon,
                previous_project=project,
                previous_execution=execution,
            )
        )

    def ask_branch(self) -> None:
        project = self.project
        if project is not None and self.ask.isEnabled():
            self.answer.setPlainText("Waiting for Jeff…")
            self.submit(lambda: self.session.branch(project))

    def select_summary_job(self) -> None:
        scope = self.voice_scope()
        if scope is None or not self.select_saved_job.isEnabled():
            return
        current = scope.summary_job_id or (self.job_target.view.job_id if self.job_target else None)
        text, chosen = QtWidgets.QInputDialog.getText(
            self.window,
            "Select saved pytest job",
            "Exact job ID:",
            text=str(current) if current is not None else "",
        )
        if not chosen or self.voice_scope() != scope:
            return
        try:
            job_id = UUID(text.strip())
        except ValueError:
            self.answer.setPlainText("Enter a valid saved job ID. No selection changed.")
            return
        self.pytest_selection = None
        base = replace(scope, summary_job_id=None)
        self.answer.setPlainText("Verifying the selected saved job…")
        self.submit(lambda: self.session.select_saved_pytest(base, job_id))

    def ask_pytest_summary(self) -> None:
        scope = self.voice_scope()
        if scope is not None and scope.summary_job_id is not None and self.ask_summary.isEnabled():
            self.answer.setPlainText("Summarizing the selected saved job…")
            self.submit(lambda: self.session.summarize_pytest(scope))

    def summary_lookup(self, scope: VoiceScope) -> Callable[[], str] | None:
        if self.voice_scope() != scope or scope.summary_job_id is None:
            return None
        return lambda: self.session.summarize_pytest(scope, spoken=True).message

    def retry_selected_pytest(self) -> None:
        scope, selection = self.voice_scope(), self.pytest_selection
        if scope is None or selection is None or not self.retry_failed.isEnabled():
            return
        self.review = self.approved_run = None
        self.workspace.tabs.setCurrentWidget(self.workspace.jobs_page)
        self.job_answer.setPlainText("Requesting a failed-test retry proposal…")
        self.submit(lambda: self.session.request_failed_retry(scope, selection), job=True)

    def request_voice_pytest(self, intent: VoiceTestIntent) -> bool:
        if (
            self.pending is not None
            or self.session.voice_proposal is None
            or not self.can_propose
            or self.proposal_uncertain
            or self.voice_scope() != intent.scope
        ):
            return False

        def request() -> ProjectAnswer:
            result = self.session.propose_pytest(intent.scope.directory, voice_scope=intent.scope)
            if result.review is not None:
                return replace(
                    result,
                    message=(
                        f"Heard: {intent.heard}\n\n{result.message}\n\n"
                        f"{review_summary(result.review.view)}\n\n"
                        "Use Review proposal to decide. Nothing was approved or started.\n\n"
                        "Full Docker manifest (read-only):\n"
                        f"{result.review.view.manifest.model_dump_json(indent=2)}"
                    ),
                )
            return result

        self.review = self.approved_run = None
        self.workspace.tabs.setCurrentWidget(self.workspace.jobs_page)
        self.job_answer.setPlainText("Requesting a proposal…")
        self.submit(request, job=True)
        return True

    def request_pytest(self) -> None:
        project = self.project
        if project is None or not self.request_tests.isEnabled():
            return
        dialog = QtWidgets.QMessageBox(self.window)
        dialog.setWindowTitle("Request pytest proposal")
        dialog.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        inputs = "\n".join(f"  • {path}" for path in PYTEST_INPUTS)
        dialog.setText(f"Project: {project}\nProfile: {PYTEST_PROFILE}\n\nInputs:\n{inputs}")
        dialog.setInformativeText(
            "Request only if you have reviewed these files as non-secret public data. "
            "Inputs and arguments may persist. This request does not approve or start a job."
        )
        submit = dialog.addButton("Request proposal", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        cancel = dialog.addButton(QtWidgets.QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(cancel)
        dialog.exec()
        if dialog.clickedButton() == submit:
            self.review = None
            self.approved_run = None
            self.job_answer.setPlainText("Requesting a proposal…")
            self.submit(lambda: self.session.propose_pytest(project), job=True)

    def open_review(self) -> None:
        review = self.review
        if review is None or not self.review_proposal.isEnabled():
            return
        decision = choose_review(self.window, review.view)
        if decision is not None:
            self.review = None  # Never reuse this review, including on an unconfirmed reply.
            self.job_answer.setPlainText("Submitting decision…")
            self.submit(lambda: self.session.decide(review, decision), job=True)

    def start_pytest(self) -> None:
        target = self.approved_run
        if target is None or not self.start_tests.isEnabled():
            return
        dialog = QtWidgets.QMessageBox(self.window)
        dialog.setWindowTitle("Start approved pytest run")
        dialog.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        dialog.setText(review_summary(target.view))
        dialog.setInformativeText("Start this exact approved Docker run once?")
        start = dialog.addButton("Start run", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        cancel = dialog.addButton(QtWidgets.QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(cancel)
        dialog.exec()
        if dialog.clickedButton() == start:
            self.approved_run = None  # An attempted Start is never offered again.
            self.job_target = target
            self.job_answer.setPlainText("Submitting Start…")
            self.submit(lambda: self.session.start_run(target), job=True)

    def failure_lookup(self, scope: VoiceScope) -> Callable[[], str | None] | None:
        target = self.job_target
        if (
            self.pytest_selection is not None
            and self.pytest_selection.job_id == scope.summary_job_id
        ):
            selected = self.pytest_selection
            target = PendingReview(selected.view, selected.scope.daemon_id)
        request = self.session.voice_review
        if (
            target is None
            or request is None
            or self.voice_scope() != scope
            or target.daemon_id != scope.daemon_id
            or target.view.project_id != scope.project_id
            or target.view.canonical_root != scope.directory
        ):
            return None
        return lambda: spoken_test_failures(request, scope, target.view)

    def inspect_pytest(self) -> None:
        target = self.job_target
        if target is not None and self.inspect_job.isEnabled():
            self.job_answer.setPlainText("Reading durable job status…")
            self.submit(lambda: self.session.inspect_run(target), job=True)

    def open_logs(self) -> None:
        target, client = self.job_target, self.session.execution
        if target is not None and client is not None and self.follow_logs.isEnabled():
            self.close_logs()
            self.log_panel = build_job_logs(
                self.job_split, LogFollow(target.view), client, self.worker, self.close_logs
            )
            self.job_split.addWidget(self.log_panel[0])
            self.job_split.setSizes([230, 260])

    def close_logs(self) -> None:
        if self.log_panel is not None:
            panel, dispose = self.log_panel
            dispose()
            panel.hide()
            panel.deleteLater()
            self.log_panel = None

    def sync_inbox(self) -> None:
        if self.workspace.tabs.currentWidget() != self.workspace.inbox_page:
            return
        directory, client = self.project, self.session.execution
        if directory is None or client is None or not self.connected or self.project_id is None:
            return
        job = self.job_target.view if self.job_target is not None else None
        job_id = job.job_id if job is not None else None
        if self.inbox_panel is not None and self.inbox_job == job_id:
            return
        self.close_inbox()
        self.inbox_panel = build_inbox(
            self.workspace.inbox_page, directory, client, self.worker, job
        )
        self.inbox_job = job_id
        self.inbox_hint.hide()
        self.workspace.inbox.addWidget(self.inbox_panel[0], 1)

    def close_inbox(self) -> None:
        if self.inbox_panel is not None:
            panel, dispose = self.inbox_panel
            dispose()
            panel.hide()
            self.workspace.inbox.removeWidget(panel)
            panel.deleteLater()
            self.inbox_panel = None
        self.inbox_hint.show()

    def submit(self, call: Callable[[], Observation | ProjectAnswer], *, job: bool = False) -> None:
        self.pending_job = job
        self.pending = self.worker.submit(call)
        self.sync_buttons()
        self.timer.start()

    def collect(self) -> None:
        pending = self.pending
        if pending is None or not pending.done():
            return
        self.timer.stop()
        self.pending = None
        output = self.job_answer if self.pending_job else self.answer
        stale = self.job_stale if self.pending_job else self.stale
        try:
            result = pending.result()
        except Exception:
            # Do not render unvetted exception text (paths, transport data, etc.).
            if not output.toPlainText():
                output.setPlainText("Could not complete the request. Refresh the connection.")
            self.connection.setText("Connection unconfirmed")
            self.mark_connection_stale()
        else:
            if isinstance(result, Observation):
                self.apply_observation(result)
            elif result.target_scope is not None and result.target_scope != self.voice_scope():
                self.proposal_uncertain |= result.proposal_uncertain or result.review is not None
            else:
                output.setPlainText(result.message)
                stale.hide()
                self.proposal_uncertain |= result.proposal_uncertain
                authority = result.review or result.approved_run
                if result.refresh_needed or (
                    authority is not None and authority.daemon_id != self.daemon_id
                ):
                    self.connection.setText("Connection unconfirmed — refresh to continue")
                    self.mark_connection_stale()
                else:
                    if result.selection is not None:
                        self.pytest_selection = result.selection
                    if result.review is not None:
                        self.review = result.review
                    if result.approved_run is not None:
                        self.close_logs()
                        self.approved_run = result.approved_run
                        self.job_target = result.approved_run
        self.sync_buttons()

    def apply_observation(self, result: Observation) -> None:
        """Re-enable actions only after the daemon and project checks return."""
        if (
            not result.connected
            or result.daemon_id != self.daemon_id
            or result.project_id != self.project_id
            or result.can_propose != self.can_propose
        ):
            self.mark_connection_stale()
        if (
            result.project_id is not None
            and self.job_target is not None
            and self.job_target.view.project_id != result.project_id
        ):
            self.job_target = None
            self.close_logs()
        self.connected = result.connected
        self.daemon_stopped = result.stopped
        self.daemon_id = result.daemon_id
        self.project_id = result.project_id
        self.can_propose = result.can_propose
        self.connection.setText(result.message)

    def dispose(self) -> None:
        self.voice.dispose()
        self.health_timer.stop()
        self.timer.stop()
        self.notification_poll.close()
        self.close_inbox()
        self.close_logs()
        self.worker.shutdown(wait=False, cancel_futures=True)


def open_console(
    client: Callable[[], ProjectClient],
    control: Callable[[], RuntimeControl],
    execution: Callable[[], FreshExecutionClient],
    start_runtime: Callable[[str], ControlSuccess | Failure],
    *,
    voice_devices: VoiceDevices = UNAVAILABLE_VOICE_DEVICES,
    voice_settings: Callable[[QtWidgets.QVBoxLayout], None] = lambda _: None,
    voice_pipeline: VoicePipeline | None = None,
    voice_live: VoiceLiveOptions = NO_LIVE_OPTIONS,
    voice_review: Callable[[FreshExecutionCall, UUID], FreshExecutionReply] | None = None,
    configure_voice: bool = False,
) -> int:
    """Run the optional console without starting or stopping the daemon implicitly."""
    app = QtWidgets.QApplication(["Jeff"])
    app.setWindowIcon(jeff_icon("app"))
    console = ConsoleWindow(
        ConsoleSession(client, control, execution, voice_review=voice_review),
        start_runtime,
        voice_devices=voice_devices,
        voice_settings=voice_settings,
        voice_pipeline=voice_pipeline,
        voice_live=voice_live,
        spoken_notifications=voice_pipeline is not None,
    )
    console.window.show()
    if configure_voice:
        QtCore.QTimer.singleShot(0, console.lifecycle.open_voice_settings)
    try:
        return int(app.exec())
    finally:
        console.dispose()
