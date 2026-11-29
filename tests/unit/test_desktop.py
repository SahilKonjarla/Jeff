"""Exercise the desktop client boundary without starting a daemon or Git."""

from datetime import UTC, datetime
from pathlib import Path
from threading import Event, get_ident
from time import monotonic, sleep
from unittest.mock import Mock
from uuid import uuid4

import pytest

from jeff.application.dispatch import DispatchReply, ProjectCall, ProjectClient
from jeff.application.questions import BranchAnswer, BranchData, QuestionSuccess
from jeff.application.runtime import (
    ControlSuccess,
    RuntimeControl,
    RuntimeIdentityData,
)
from jeff.interfaces.desktop.session import ConsoleSession


def test_branch_uses_daemon_dispatch_and_displays_scope(tmp_path: Path) -> None:
    client = Mock(spec=ProjectClient)
    control = Mock(spec=RuntimeControl)
    session = ConsoleSession(lambda: client, lambda: control)
    project_id = str(uuid4())
    identity = RuntimeIdentityData(instance_id=uuid4(), pid=44)

    def reply(call: ProjectCall) -> DispatchReply:
        assert call.directory == tmp_path
        assert call.operation == "ask" and call.question == "what branch am I on?"
        return DispatchReply(
            request_id=call.request_id,
            identity=identity,
            result=QuestionSuccess(
                data=BranchAnswer(
                    project_id=project_id,
                    root=str(tmp_path),
                    observed_at=datetime.now(UTC),
                    branch=BranchData(name="main", commit="1" * 40, detached=False, unborn=False),
                )
            ),
        )

    client.execute.side_effect = reply
    answer = session.branch(tmp_path)
    request = client.execute.call_args.args[0]
    assert not answer.refresh_needed
    assert "Branch: main" in answer.message
    assert f"Project ID: {project_id}" in answer.message
    assert f"Request ID: {request.request_id}" in answer.message
    assert control.mock_calls == []


def test_qt_checks_connection_off_thread_and_disables_ask_when_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    from jeff.interfaces.desktop.window import ConsoleWindow

    app = widgets.QApplication.instance() or widgets.QApplication([])
    control = Mock(spec=RuntimeControl)
    client = Mock(spec=ProjectClient)
    check_thread: list[int] = []
    completed = Event()

    def stopped() -> ControlSuccess:
        check_thread.append(get_ident())
        completed.set()
        return ControlSuccess.model_validate({"data": {"state": "stopped"}})

    control.status.side_effect = stopped
    window = ConsoleWindow(ConsoleSession(lambda: client, lambda: control))
    try:
        assert completed.wait(2)
        deadline = monotonic() + 2
        while window.pending is not None and monotonic() < deadline:
            app.processEvents()
            sleep(0.01)
        assert window.pending is None
        assert check_thread and check_thread[0] != get_ident()
        assert "Disconnected" in window.connection.text()
        assert not window.ask.isEnabled()
        client.execute.assert_not_called()
        control.start.assert_not_called()
        control.stop.assert_not_called()
    finally:
        window.dispose()
        window.window.close()
