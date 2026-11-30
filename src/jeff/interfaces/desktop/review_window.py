"""Exact Docker approval dialog with a non-mutating default action."""

from PySide6 import QtCore, QtWidgets  # type: ignore[import-not-found,unused-ignore]

from jeff.application.execution import FreshExecutionView

from .review import review_summary
from .session import ReviewDecision


def choose_review(parent: QtWidgets.QWidget, view: FreshExecutionView) -> ReviewDecision | None:
    dialog = QtWidgets.QDialog(parent)
    dialog.setWindowTitle("Review exact pytest proposal")
    dialog.resize(850, 640)
    layout = QtWidgets.QVBoxLayout(dialog)
    summary = QtWidgets.QLabel(review_summary(view))
    summary.setTextFormat(QtCore.Qt.TextFormat.PlainText)
    summary.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
    summary.setWordWrap(True)
    layout.addWidget(summary)
    layout.addWidget(QtWidgets.QLabel("Full Docker manifest (read-only)"))
    details = QtWidgets.QPlainTextEdit()
    details.setReadOnly(True)
    # The summary is for scanning; the exact outer manifest stays available for review.
    details.setPlainText(view.manifest.model_dump_json(indent=2))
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
    if choice == 1:
        return "approve"
    if choice == 2:
        return "deny"
    return None
