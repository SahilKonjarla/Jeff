"""Bounded read-only polling on the console's existing client worker."""

from collections.abc import Callable
from concurrent.futures import Executor, Future
from pathlib import Path

from PySide6 import QtCore, QtWidgets  # type: ignore[import-not-found,unused-ignore]

from jeff.application.execution import FreshExecutionClient

from .inbox import InboxResult, request_inbox
from .native_alerts import NativeAlerts
from .notifications import NotificationBaseline


class NotificationPoll:
    """Poll once at a time without advancing the inbox or interrupting modal review."""

    def __init__(
        self,
        parent: QtWidgets.QWidget,
        worker: Executor,
        client: Callable[[], FreshExecutionClient] | None,
        selected: Callable[[], Path | None],
    ) -> None:
        self.worker = worker
        self.client = client
        self.selected = selected
        self.baseline = NotificationBaseline()
        self.alerts = NativeAlerts(parent)
        self.generation = 0
        self.pending: tuple[Path, int, Future[InboxResult]] | None = None
        self.quiet = QtWidgets.QCheckBox("Quiet mode", parent)
        self.quiet.toggled.connect(self.reset)
        self.quiet.setToolTip(
            "Suppress native completion alerts without acknowledging inbox entries."
            if self.alerts.available
            else "Native alerts are unavailable. The durable inbox still works."
        )
        self.quiet.setEnabled(self.alerts.available and client is not None)
        self.timer = QtCore.QTimer(parent)
        self.timer.setInterval(750)
        self.timer.timeout.connect(self.tick)
        if self.alerts.available and client is not None:
            self.timer.start()

    def reset(self) -> None:
        self.generation += 1
        self.baseline.reset()

    def tick(self) -> None:
        directory = self.selected()
        pending = self.pending
        if pending is not None:
            path, generation, future = pending
            if not future.done() or QtWidgets.QApplication.activeModalWidget() is not None:
                return
            self.pending = None
            # A project or quiet-mode change can invalidate a read already on the worker.
            if directory != path or generation != self.generation:
                return
            try:
                result = future.result()
            except Exception:
                self.reset()
                return
            notices = self.baseline.observe(result, quiet=self.quiet.isChecked())
            if notices:
                self.alerts.deliver(path.name, notices)
            return
        if (
            self.client is not None
            and directory is not None
            and QtWidgets.QApplication.activeModalWidget() is None
        ):
            future = self.worker.submit(request_inbox, self.client, directory, "watch.pending")
            self.pending = (directory, self.generation, future)

    def close(self) -> None:
        self.timer.stop()
        if self.pending is not None:
            self.pending[2].cancel()
        self.alerts.close()
