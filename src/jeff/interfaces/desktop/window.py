"""Connected macOS console; all client I/O runs outside the Qt event loop."""

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from uuid import UUID

from PySide6 import QtCore, QtWidgets  # type: ignore[import-not-found,unused-ignore]

from jeff.application.dispatch import ProjectClient
from jeff.application.execution import FreshExecutionClient
from jeff.application.projects import Failure
from jeff.application.runtime import ControlSuccess, RuntimeControl

from .inbox_window import show_inbox
from .lifecycle import DesktopControls
from .log_follow import LogFollow
from .log_window import show_job_logs
from .notification_poll import NotificationPoll
from .review import review_summary
from .session import (
    PYTEST_INPUTS,
    PYTEST_PROFILE,
    ConsoleSession,
    Observation,
    PendingReview,
    ProjectAnswer,
    ReviewDecision,
)


class ConsoleWindow:
    """Render one manually selected project and allow one in-flight client call."""

    def __init__(
        self,
        session: ConsoleSession,
        start_runtime: Callable[[str], ControlSuccess | Failure] | None = None,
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
        self.pending: Future[Observation | ProjectAnswer] | None = None
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jeff-desktop")
        self.window = QtWidgets.QWidget()
        self.window.setWindowTitle("Jeff — Project Console")
        self.window.resize(700, 410)
        layout = QtWidgets.QVBoxLayout(self.window)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        title = QtWidgets.QLabel("Project Console")
        font = title.font()
        font.setPointSize(21)
        font.setBold(True)
        title.setFont(font)
        layout.addWidget(title)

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
        actions = QtWidgets.QHBoxLayout()
        actions.addWidget(self.ask)
        self.request_tests = QtWidgets.QPushButton("Request pytest run…")
        self.request_tests.clicked.connect(self.request_pytest)
        actions.addWidget(self.request_tests)
        self.review_proposal = QtWidgets.QPushButton("Review proposal…")
        self.review_proposal.clicked.connect(self.open_review)
        actions.addWidget(self.review_proposal)
        layout.addLayout(actions)
        job_actions = QtWidgets.QHBoxLayout()
        self.start_tests = QtWidgets.QPushButton("Start approved run…")
        self.start_tests.clicked.connect(self.start_pytest)
        job_actions.addWidget(self.start_tests)
        self.inspect_job = QtWidgets.QPushButton("Refresh job status")
        self.inspect_job.clicked.connect(self.inspect_pytest)
        job_actions.addWidget(self.inspect_job)
        self.follow_logs = QtWidgets.QPushButton("Follow job logs…")
        self.follow_logs.clicked.connect(self.open_logs)
        job_actions.addWidget(self.follow_logs)
        self.inbox = QtWidgets.QPushButton("Job watches and inbox…")
        self.inbox.clicked.connect(self.open_inbox)
        job_actions.addWidget(self.inbox)
        layout.addLayout(job_actions)
        self.notification_poll = NotificationPoll(
            self.window,
            self.worker,
            self.session.execution,
            lambda: self.project if self.connected and self.project_id is not None else None,
        )
        layout.addWidget(self.notification_poll.quiet)
        self.lifecycle = DesktopControls(
            self.window,
            self.notification_poll.alerts.tray,
            self.notification_poll.quiet,
            start_runtime,
            self.session.control,
            self.submit,
            self.choose_project,
        )
        layout.addLayout(self.lifecycle.row)
        self.stale = QtWidgets.QLabel(
            "Stale — these results were not refreshed on this connection."
        )
        self.stale.setWordWrap(True)
        self.stale.hide()
        layout.addWidget(self.stale)
        self.answer = QtWidgets.QPlainTextEdit()
        self.answer.setReadOnly(True)
        self.answer.setPlaceholderText("Select a project and ask Jeff about its Git branch.")
        layout.addWidget(self.answer, 1)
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

    def sync_buttons(self) -> None:
        idle = self.pending is None
        self.refresh.setEnabled(idle)
        self.choose.setEnabled(idle)
        self.lifecycle.sync(
            idle=idle,
            stopped=self.daemon_stopped,
            running=self.daemon_id is not None and not self.daemon_stopped,
        )
        project_ready = idle and self.connected and self.project_id is not None
        self.ask.setEnabled(project_ready)
        self.review_proposal.setEnabled(
            project_ready and self.can_propose and self.review is not None
        )
        self.request_tests.setEnabled(
            project_ready and self.can_propose and not self.proposal_uncertain
        )
        self.start_tests.setEnabled(
            project_ready
            and self.can_propose
            and self.approved_run is not None
            and not self.proposal_uncertain
        )
        self.inspect_job.setEnabled(project_ready and self.job_target is not None)
        self.follow_logs.setEnabled(
            project_ready and self.job_target is not None and self.session.execution is not None
        )
        self.inbox.setEnabled(project_ready and self.session.execution is not None)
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
            self.selected.setText(chosen)
            self.answer.clear()
            self.stale.hide()
            self.refresh_connection()

    def mark_connection_stale(self) -> None:
        self.connected = False
        self.daemon_stopped = False
        self.daemon_id = None
        self.project_id = None
        self.can_propose = False
        self.notification_poll.reset()
        self.review = None
        self.approved_run = None
        self.stale.setVisible(bool(self.answer.toPlainText()))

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
            self.answer.setPlainText("Requesting a proposal…")
            self.submit(lambda: self.session.propose_pytest(project))

    def open_review(self) -> None:
        review = self.review
        if review is None or not self.review_proposal.isEnabled():
            return
        dialog = QtWidgets.QDialog(self.window)
        dialog.setWindowTitle("Review exact pytest proposal")
        dialog.resize(850, 640)
        layout = QtWidgets.QVBoxLayout(dialog)
        summary = QtWidgets.QLabel(review_summary(review.view))
        summary.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        summary.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        summary.setWordWrap(True)
        layout.addWidget(summary)
        layout.addWidget(QtWidgets.QLabel("Full Docker manifest (read-only)"))
        details = QtWidgets.QPlainTextEdit()
        details.setReadOnly(True)
        details.setPlainText(review.view.manifest.model_dump_json(indent=2))
        layout.addWidget(details, 1)
        layout.addWidget(QtWidgets.QLabel("Approving or denying this digest does not start a job."))
        actions = QtWidgets.QHBoxLayout()
        actions.addStretch(1)
        close = QtWidgets.QPushButton("Close without decision")
        close.clicked.connect(dialog.reject)
        close.setDefault(True)
        close.setFocus()
        actions.addWidget(close)
        for label, code in (("Deny proposal", 2), ("Approve proposal", 1)):
            button = QtWidgets.QPushButton(label)
            button.setAutoDefault(False)
            button.clicked.connect(lambda checked=False, result=code: dialog.done(result))
            actions.addWidget(button)
        layout.addLayout(actions)
        choice = dialog.exec()
        if choice in (1, 2):
            decision: ReviewDecision = "approve" if choice == 1 else "deny"
            self.review = None  # Never reuse this review, including on an unconfirmed reply.
            self.answer.setPlainText("Submitting decision…")
            self.submit(lambda: self.session.decide(review, decision))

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
            self.answer.setPlainText("Submitting Start…")
            self.submit(lambda: self.session.start_run(target))

    def inspect_pytest(self) -> None:
        target = self.job_target
        if target is not None and self.inspect_job.isEnabled():
            self.answer.setPlainText("Reading durable job status…")
            self.submit(lambda: self.session.inspect_run(target))

    def open_logs(self) -> None:
        target, client = self.job_target, self.session.execution
        if target is not None and client is not None and self.follow_logs.isEnabled():
            show_job_logs(self.window, LogFollow(target.view), client, self.worker)

    def open_inbox(self) -> None:
        directory, client = self.project, self.session.execution
        if directory is None or client is None or not self.inbox.isEnabled():
            return
        job = self.job_target.view if self.job_target is not None else None
        show_inbox(self.window, directory, client, self.worker, job)

    def submit(self, call: Callable[[], Observation | ProjectAnswer]) -> None:
        self.pending = self.worker.submit(call)
        self.sync_buttons()
        self.timer.start()

    def collect(self) -> None:
        pending = self.pending
        if pending is None or not pending.done():
            return
        self.timer.stop()
        self.pending = None
        try:
            result = pending.result()
        except Exception:
            # Do not render unvetted exception text (paths, transport data, etc.).
            if not self.answer.toPlainText():
                self.answer.setPlainText("Could not complete the request. Refresh the connection.")
            self.connection.setText("Connection unconfirmed")
            self.mark_connection_stale()
        else:
            if isinstance(result, Observation):
                self.apply_observation(result)
            else:
                self.answer.setPlainText(result.message)
                self.stale.hide()
                self.proposal_uncertain |= result.proposal_uncertain
                authority = result.review or result.approved_run
                if result.refresh_needed or (
                    authority is not None and authority.daemon_id != self.daemon_id
                ):
                    self.connection.setText("Connection unconfirmed — refresh to continue")
                    self.mark_connection_stale()
                else:
                    if result.review is not None:
                        self.review = result.review
                    if result.approved_run is not None:
                        self.approved_run = result.approved_run
                        self.job_target = result.approved_run
        self.sync_buttons()

    def apply_observation(self, result: Observation) -> None:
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
        self.connected = result.connected
        self.daemon_stopped = result.stopped
        self.daemon_id = result.daemon_id
        self.project_id = result.project_id
        self.can_propose = result.can_propose
        self.connection.setText(result.message)

    def dispose(self) -> None:
        self.health_timer.stop()
        self.timer.stop()
        self.notification_poll.close()
        self.worker.shutdown(wait=False, cancel_futures=True)


def open_console(
    client: Callable[[], ProjectClient],
    control: Callable[[], RuntimeControl],
    execution: Callable[[], FreshExecutionClient],
    start_runtime: Callable[[str], ControlSuccess | Failure],
) -> int:
    app = QtWidgets.QApplication(["jeff desktop"])
    console = ConsoleWindow(ConsoleSession(client, control, execution), start_runtime)
    console.window.show()
    try:
        return app.exec()
    finally:
        console.dispose()
