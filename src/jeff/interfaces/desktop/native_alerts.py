"""macOS alert presentation for newly observed durable inbox entries."""

from PySide6 import QtWidgets  # type: ignore[import-not-found,unused-ignore]

from jeff.application.execution.watch import JobNotification

from .icons import jeff_icon


class NativeAlerts:
    """Use the optional Cocoa tray for best-effort display, never for durable ACK."""

    def __init__(self, parent: QtWidgets.QWidget) -> None:
        self.tray = QtWidgets.QSystemTrayIcon(parent)
        self.available = self.tray.isSystemTrayAvailable() and self.tray.supportsMessages()
        if self.tray.isSystemTrayAvailable():
            self.tray.setIcon(jeff_icon("tray"))
            self.tray.setToolTip("Jeff")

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
        # Qt can request presentation; only the OS/user can confirm the banner was seen.
        self.tray.showMessage(title, message, QtWidgets.QSystemTrayIcon.MessageIcon.Information)

    def close(self) -> None:
        self.tray.hide()
