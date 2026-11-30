"""macOS alert presentation for newly observed durable inbox entries."""

from PySide6 import QtWidgets  # type: ignore[import-not-found,unused-ignore]

from jeff.application.execution.watch import JobNotification


class NativeAlerts:
    def __init__(self, parent: QtWidgets.QWidget) -> None:
        self.tray = QtWidgets.QSystemTrayIcon(parent)
        self.available = self.tray.isSystemTrayAvailable() and self.tray.supportsMessages()
        if self.tray.isSystemTrayAvailable():
            icon = parent.style().standardIcon(
                QtWidgets.QStyle.StandardPixmap.SP_MessageBoxInformation
            )
            self.tray.setIcon(icon)
            self.tray.setToolTip("Jeff completion notifications")

    def deliver(self, project: str, notifications: tuple[JobNotification, ...]) -> None:
        if not self.available or not notifications:
            return
        if len(notifications) == 1:
            notice = notifications[0]
            title = f"Jeff — {project}: job {notice.outcome}"
            message = f"Job: {notice.job_id}\nNotification: {notice.notification_id}"
        else:
            title = f"Jeff — {project}"
            message = f"{len(notifications)} jobs completed. See Job watches and inbox."
        self.tray.show()
        self.tray.showMessage(title, message, QtWidgets.QSystemTrayIcon.MessageIcon.Information)

    def close(self) -> None:
        self.tray.hide()
