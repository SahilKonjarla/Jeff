"""Connected macOS console; all client I/O runs outside the Qt event loop."""

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from PySide6 import QtCore, QtWidgets  # type: ignore[import-not-found,unused-ignore]

from jeff.application.dispatch import ProjectClient
from jeff.application.runtime import RuntimeControl

from .session import ConsoleSession, Observation, ProjectAnswer


class ConsoleWindow:
    """Render one manually selected project and allow one in-flight client call."""

    def __init__(self, session: ConsoleSession) -> None:
        self.session = session
        self.project: Path | None = None
        self.connected = False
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
        layout.addWidget(self.ask)
        self.answer = QtWidgets.QPlainTextEdit()
        self.answer.setReadOnly(True)
        self.answer.setPlaceholderText("Select a project and ask Jeff about its Git branch.")
        layout.addWidget(self.answer, 1)
        self.timer = QtCore.QTimer(self.window)
        self.timer.setInterval(35)
        self.timer.timeout.connect(self.collect)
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
        self.ask.setEnabled(idle and self.connected and self.project is not None)

    def choose_project(self) -> None:
        chosen = QtWidgets.QFileDialog.getExistingDirectory(
            self.window, "Choose registered project"
        )
        if chosen:
            self.project = Path(chosen)
            self.selected.setText(chosen)
            self.answer.clear()
            self.sync_buttons()

    def refresh_connection(self) -> None:
        if self.pending is None:
            self.connection.setText("Checking daemon connection…")
            self.answer.clear()
            self.submit(self.session.observe)

    def ask_branch(self) -> None:
        project = self.project
        if self.pending is None and self.connected and project is not None:
            self.answer.setPlainText("Waiting for Jeff…")
            self.submit(lambda: self.session.branch(project))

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
            self.answer.setPlainText("Could not complete the request. Refresh the connection.")
            self.connection.setText("Connection unconfirmed")
            self.connected = False
        else:
            if isinstance(result, Observation):
                self.connected = result.connected
                self.connection.setText(result.message)
            else:
                self.answer.setPlainText(result.message)
                if result.refresh_needed:
                    self.connected = False
                    self.connection.setText("Connection unconfirmed — refresh to continue")
        self.sync_buttons()

    def dispose(self) -> None:
        self.timer.stop()
        self.worker.shutdown(wait=False, cancel_futures=True)


def open_console(client: Callable[[], ProjectClient], control: Callable[[], RuntimeControl]) -> int:
    app = QtWidgets.QApplication(["jeff desktop"])
    console = ConsoleWindow(ConsoleSession(client, control))
    console.window.show()
    try:
        return app.exec()
    finally:
        console.dispose()
