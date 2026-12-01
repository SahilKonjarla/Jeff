"""Bounded read-only polling on the console's existing client worker.

Native and spoken presentation share the same baseline. Muting or declining
presentation never acknowledges a durable notification or queues a replay.
"""

from collections.abc import Callable
from concurrent.futures import Executor, Future
from pathlib import Path

from PySide6 import QtCore, QtWidgets  # type: ignore[import-not-found,unused-ignore]

from jeff.application.execution import FreshExecutionClient
from jeff.application.execution.watch import JobNotification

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
        *,
        read: Callable[[Path], InboxResult] | None = None,
        spoken: Callable[[InboxResult, JobNotification], None] | None = None,
    ) -> None:
        self.worker = worker
        if read is None and client is not None:

            def read_existing(path: Path) -> InboxResult:
                return request_inbox(client, path, "watch.pending")

            read = read_existing
        self.read, self.spoken = read, spoken
        self.selected = selected
        self.baseline = NotificationBaseline()
        self.alerts = NativeAlerts(parent)
        self.generation = 0
        self.pending: tuple[Path, int, Future[InboxResult]] | None = None
        self.quiet = QtWidgets.QCheckBox("Quiet mode", parent)
        self.quiet.toggled.connect(self.reset)
        self.quiet.setToolTip(
            "Suppress completion alerts without acknowledging inbox entries."
            if self.alerts.available or spoken is not None
            else "Native alerts are unavailable. The durable inbox still works."
        )
        enabled = (self.alerts.available or spoken is not None) and self.read is not None
        self.quiet.setEnabled(enabled)
        self.timer = QtCore.QTimer(parent)
        self.timer.setInterval(750)
        self.timer.timeout.connect(self.tick)
        if enabled:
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
            if notices and self.alerts.available:
                self.alerts.deliver(path.name, notices)
            if notices and self.spoken is not None:
                self.spoken(result, notices[0])
            return
        if (
            self.read is not None
            and directory is not None
            and QtWidgets.QApplication.activeModalWidget() is None
        ):
            future = self.worker.submit(self.read, directory)
            self.pending = (directory, self.generation, future)

    def close(self) -> None:
        self.timer.stop()
        if self.pending is not None:
            self.pending[2].cancel()
        self.alerts.close()
