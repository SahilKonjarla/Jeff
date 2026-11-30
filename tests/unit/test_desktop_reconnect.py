"""Reconnect verifies the selected scope without replaying a mutation."""

from pathlib import Path
from unittest.mock import Mock
from uuid import UUID, uuid4

from jeff.application.dispatch import DispatchReply, ProjectCall, ProjectClient
from jeff.application.execution import FreshExecutionCall, FreshExecutionClient, FreshExecutionReply
from jeff.application.execution.watch import WatchInbox
from jeff.application.projects import ProjectData, Success
from jeff.application.runtime import ControlSuccess, RuntimeControl, RuntimeIdentityData
from jeff.interfaces.desktop.session import ConsoleSession


def test_reconnect_reads_scope_on_new_daemon_and_rejects_mixed_reply(tmp_path: Path) -> None:
    previous, replacement, project_id = uuid4(), uuid4(), uuid4()
    control = Mock(spec=RuntimeControl)
    projects = Mock(spec=ProjectClient)
    execution = Mock(spec=FreshExecutionClient)
    session = ConsoleSession(lambda: projects, lambda: control, lambda: execution)
    observed_id: UUID = previous
    control.status.return_value = ControlSuccess.model_validate(
        {
            "data": {
                "state": "running",
                "identity": {"instance_id": replacement, "pid": 40},
                "control_ready": True,
                "application_ready": True,
                "available_operations": [
                    "ask.branch",
                    "ask.changes",
                    "init",
                    "config",
                    "receipt.inspect",
                    "activity.trace",
                    "activity.replay",
                    "debug.last",
                    "history.list",
                    "execution.v1",
                ],
                "storage": {
                    "state": "ready",
                    "schema_version": 1,
                    "backend": "postgresql",
                    "retention_days": 30,
                    "settings_source": "existing_file",
                },
            }
        }
    )

    def config(call: ProjectCall) -> DispatchReply:
        assert call.operation == "config" and call.directory == tmp_path
        return DispatchReply(
            request_id=call.request_id,
            identity=RuntimeIdentityData(instance_id=observed_id, pid=40),
            result=Success(
                data=ProjectData(project_id=str(project_id), root=str(tmp_path), config_path="")
            ),
        )

    def inbox(call: FreshExecutionCall) -> FreshExecutionReply:
        assert call.operation == "watch.pending" and call.watch_target is None
        return FreshExecutionReply(
            operation=call.operation,
            request_id=call.request_id,
            identity=replacement,
            ok=True,
            watch=WatchInbox(project_id=project_id),
        )

    projects.execute.side_effect = config
    execution.fresh.side_effect = inbox
    stale = session.observe(tmp_path, previous_daemon=previous, previous_project=project_id)
    assert not stale.connected and not stale.can_propose
    execution.fresh.assert_not_called()

    # The same project identity is usable only after the new owner answers both reads.
    observed_id = replacement
    ready = session.observe(tmp_path, previous_daemon=previous, previous_project=project_id)
    assert ready.connected and ready.can_propose
    assert ready.daemon_id == replacement and ready.project_id == project_id
    assert projects.execute.call_count == 2
    assert execution.fresh.call_count == 1
    control.start.assert_not_called()
    control.stop.assert_not_called()
