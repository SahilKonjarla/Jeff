"""Shared heading and native tab layout for the desktop workspace.

The scope header stays shared; navigating to Jobs after a proposal does not
change the selected project or itself authorize an action.
"""

from PySide6 import QtWidgets  # type: ignore[import-not-found,unused-ignore]

from .icons import jeff_icon


class Workspace:
    """Lay out project, job and inbox views without making daemon calls."""

    def __init__(self, window: QtWidgets.QWidget) -> None:
        window.setWindowIcon(jeff_icon("app"))
        window.setWindowTitle("Jeff — Project workspace")
        window.resize(860, 570)
        self.root = QtWidgets.QVBoxLayout(window)
        self.root.setContentsMargins(24, 20, 24, 20)
        self.root.setSpacing(12)
        header = QtWidgets.QHBoxLayout()
        icon = QtWidgets.QLabel()
        icon.setPixmap(jeff_icon("app").pixmap(44, 44))
        header.addWidget(icon)
        titles = QtWidgets.QVBoxLayout()
        title = QtWidgets.QLabel("Jeff")
        font = title.font()
        font.setPointSize(24)
        font.setBold(True)
        title.setFont(font)
        titles.addWidget(title)
        titles.addWidget(QtWidgets.QLabel("Project workspace"))
        header.addLayout(titles, 1)
        self.root.addLayout(header)
        self.tabs = QtWidgets.QTabWidget(window)
        self.tabs.setDocumentMode(True)
        self.console, console_page = self._add_tab("Console")
        self.jobs, self.jobs_page = self._add_tab("Jobs")
        self.inbox, self.inbox_page = self._add_tab("Inbox")
        console_page.setAccessibleName("Project conversation")
        self.jobs_page.setAccessibleName("Job review and results")
        self.inbox_page.setAccessibleName("Project notifications")

    def _add_tab(self, name: str) -> tuple[QtWidgets.QVBoxLayout, QtWidgets.QWidget]:
        page = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(page)
        layout.setContentsMargins(12, 12, 12, 12)
        self.tabs.addTab(page, name)
        return layout, page
