"""Bounded Qt log viewer sharing the console's client worker."""

from collections.abc import Callable
from concurrent.futures import Executor, Future
from time import monotonic

from PySide6 import QtCore, QtWidgets  # type: ignore[import-not-found,unused-ignore]

from jeff.application.execution import FreshExecutionCall, FreshExecutionClient, FreshExecutionReply

from .log_follow import LogFollow, read_log_page


def build_job_logs(
    parent: QtWidgets.QWidget,
    follow: LogFollow,
    client: Callable[[], FreshExecutionClient],
    worker: Executor,
    close_viewer: Callable[[], None],
) -> tuple[QtWidgets.QWidget, Callable[[], None]]:
    """The embedded viewer owns only a read cursor; close never signals the job."""
    panel = QtWidgets.QWidget(parent)
    layout = QtWidgets.QVBoxLayout(panel)
    layout.addWidget(QtWidgets.QLabel(f"Job: {follow.target.job_id}"))
    status = QtWidgets.QLabel(follow.status)
    status.setWordWrap(True)
    layout.addWidget(status)
    text = QtWidgets.QPlainTextEdit()
    text.setReadOnly(True)
    text.setLineWrapMode(QtWidgets.QPlainTextEdit.LineWrapMode.NoWrap)
    layout.addWidget(text, 1)
    close = QtWidgets.QPushButton("Close viewer")
    close.clicked.connect(close_viewer)
    layout.addWidget(close)

    pending: tuple[FreshExecutionCall, Future[FreshExecutionReply | None]] | None = None
    # Bound viewer polling independently of the daemon's execution deadline.
    deadline = monotonic() + 900
    rendered = ""
    timer = QtCore.QTimer(panel)
    timer.setInterval(250)

    def fetch(call: FreshExecutionCall) -> FreshExecutionReply | None:
        return read_log_page(client(), call)

    def tick() -> None:
        nonlocal pending, rendered
        if monotonic() >= deadline:
            follow.stop("Stopped following after 15 minutes. No job stop was requested.")
        elif pending is None:
            call = follow.request()
            pending = (call, worker.submit(fetch, call))
            return
        elif pending[1].done():
            call, future = pending
            pending = None
            try:
                reply = future.result()
            except Exception:
                reply = None
            follow.apply(call, reply)
        else:
            return
        if rendered != follow.text:
            rendered = follow.text
            text.setPlainText(rendered)
            scrollbar = text.verticalScrollBar()
            scrollbar.setValue(scrollbar.maximum())
        notices = [follow.status]
        if follow.dropped:
            notices.append("Earlier or incomplete output is unavailable.")
        if follow.clipped:
            notices.append("Viewer truncated to the latest 64 KiB.")
        status.setText("\n".join(notices))
        if follow.finished:
            timer.stop()

    timer.timeout.connect(tick)
    timer.start()
    tick()

    def dispose() -> None:
        timer.stop()
        if pending is not None:
            pending[1].cancel()  # Cancels at most a queued client read, never the job.

    return panel, dispose
