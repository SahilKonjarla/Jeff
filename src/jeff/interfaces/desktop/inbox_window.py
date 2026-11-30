"""Explicit watch registration and inbox acknowledgement for one project."""

from collections.abc import Callable
from concurrent.futures import Executor, Future
from pathlib import Path
from uuid import UUID

from PySide6 import QtCore, QtWidgets  # type: ignore[import-not-found,unused-ignore]

from jeff.application.execution import FreshExecutionClient, FreshExecutionView
from jeff.application.execution.watch import JobNotification, WatchOperation

from .inbox import InboxResult, request_inbox


def show_inbox(
    parent: QtWidgets.QWidget,
    directory: Path,
    client: Callable[[], FreshExecutionClient],
    worker: Executor,
    job: FreshExecutionView | None,
) -> None:
    dialog = QtWidgets.QDialog(parent)
    dialog.setWindowTitle("Jeff — Project inbox")
    dialog.resize(760, 410)
    layout = QtWidgets.QVBoxLayout(dialog)
    project = QtWidgets.QLabel(str(directory))
    project.setTextFormat(QtCore.Qt.TextFormat.PlainText)
    project.setWordWrap(True)
    layout.addWidget(project)
    status = QtWidgets.QLabel("Reading project inbox…")
    status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
    status.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
    status.setWordWrap(True)
    layout.addWidget(status)
    notices = QtWidgets.QListWidget()
    layout.addWidget(notices, 1)
    controls = QtWidgets.QHBoxLayout()
    refresh = QtWidgets.QPushButton("Refresh inbox")
    watch = QtWidgets.QPushButton("Watch selected job")
    if job is not None:
        watch.setToolTip(f"Register a durable watch for job {job.job_id}.")
    acknowledge = QtWidgets.QPushButton("Acknowledge selected notification")
    close = QtWidgets.QPushButton("Close inbox")
    close.clicked.connect(dialog.reject)
    close.setDefault(True)
    for button in (refresh, watch, acknowledge, close):
        if button is not close:
            button.setAutoDefault(False)
        controls.addWidget(button)
    layout.addLayout(controls)

    items: tuple[JobNotification, ...] = ()
    project_id: UUID | None = job.project_id if job is not None else None
    pending: Future[InboxResult] | None = None
    timer = QtCore.QTimer(dialog)
    timer.setInterval(60)
    current_inbox = False

    def sync() -> None:
        idle = pending is None
        refresh.setEnabled(idle)
        watch.setEnabled(idle and current_inbox and job is not None)
        acknowledge.setEnabled(idle and current_inbox and 0 <= notices.currentRow() < len(items))

    def submit(operation: WatchOperation, target: UUID | None = None) -> None:
        nonlocal pending, current_inbox
        if pending is not None:
            return
        current_inbox = False
        pending = worker.submit(
            request_inbox, client, directory, operation, target=target, project_id=project_id
        )
        status.setText("Waiting for Jeff…")
        sync()
        timer.start()

    def collect() -> None:
        nonlocal pending, items, project_id, current_inbox
        if pending is None or not pending.done():
            return
        timer.stop()
        try:
            result = pending.result()
        except Exception:
            result = InboxResult(
                "Request could not be confirmed. Refresh the inbox; no retry sent."
            )
        pending = None
        status.setText(result.message)
        inbox = result.inbox
        if inbox is None:
            items = ()
            notices.clear()
        elif inbox.watched_job_id is not None:
            # A watch reply does not represent the current inbox.
            items = ()
            notices.clear()
            status.setText(f"{result.message}\nRefresh the inbox to see pending notifications.")
        elif inbox.acknowledged_id is not None:
            items = tuple(n for n in items if n.notification_id != inbox.acknowledged_id)
            notices.clear()
            status.setText(f"{result.message}\nRefresh the inbox for the current list.")
        else:
            project_id = inbox.project_id
            items = inbox.notifications
            notices.clear()
            for item in items:
                notices.addItem(f"{item.outcome} — {item.notification_id}\nJob: {item.job_id}")
            current_inbox = True
        sync()

    def register_watch() -> None:
        if job is not None and watch.isEnabled():
            submit("watch.job", job.job_id)

    def ack_selected() -> None:
        row = notices.currentRow()
        if acknowledge.isEnabled() and 0 <= row < len(items):
            submit("watch.ack", items[row].notification_id)

    timer.timeout.connect(collect)
    refresh.clicked.connect(lambda: submit("watch.pending"))
    watch.clicked.connect(register_watch)
    acknowledge.clicked.connect(ack_selected)
    notices.currentRowChanged.connect(sync)
    submit("watch.pending")
    try:
        dialog.exec()
    finally:
        timer.stop()
        if pending is not None:
            pending.cancel()  # Never acknowledges an unseen notification or cancels a job.
