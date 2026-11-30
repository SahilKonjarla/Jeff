"""Desktop watches and acknowledgements use the daemon's existing inbox contracts."""

from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest

from jeff.application.execution import FreshExecutionCall, FreshExecutionClient, FreshExecutionReply
from jeff.application.execution.watch import (
    JobNotification,
    WatchInbox,
    WatchOperation,
    notification_id_for,
)
from jeff.interfaces.desktop.inbox import request_inbox


@pytest.mark.parametrize("operation", ["watch.pending", "watch.job", "watch.ack"])
def test_inbox_sends_only_requested_operation(tmp_path: Path, operation: WatchOperation) -> None:
    client = Mock(spec=FreshExecutionClient)
    project_id, job_id, daemon_id = uuid4(), uuid4(), uuid4()
    notice_id = notification_id_for(project_id, job_id)
    target = {"watch.job": job_id, "watch.ack": notice_id}.get(operation)

    def reply(call: FreshExecutionCall) -> FreshExecutionReply:
        assert call.directory == tmp_path
        assert call.operation == operation and call.watch_target == target
        assert call.approval_id is None and call.reviewed_manifest_digest is None
        inbox = WatchInbox(project_id=project_id)
        if operation == "watch.job":
            inbox = WatchInbox(
                project_id=project_id, watched_job_id=job_id, notification_id=notice_id
            )
        elif operation == "watch.ack":
            inbox = WatchInbox(project_id=project_id, acknowledged_id=notice_id)
        else:
            inbox = WatchInbox(
                project_id=project_id,
                notifications=(
                    JobNotification(
                        notification_id=notice_id, job_id=job_id, outcome="failed", exit_code=1
                    ),
                ),
            )
        return FreshExecutionReply(
            operation=operation,
            request_id=call.request_id,
            identity=daemon_id,
            ok=True,
            watch=inbox,
        )

    client.fresh.side_effect = reply
    result = request_inbox(
        lambda: client, tmp_path, operation, target=target, project_id=project_id
    )
    # A pending read must not send a hidden acknowledgement.
    assert client.fresh.call_count == 1
    assert result.daemon_id == daemon_id and result.inbox is not None
    if operation == "watch.pending":
        assert result.inbox.notifications[0].notification_id == notice_id
    else:
        assert str(notice_id) in result.message


def test_uncertain_acknowledgement_is_not_retried(tmp_path: Path) -> None:
    client = Mock(spec=FreshExecutionClient)
    client.fresh.side_effect = OSError
    result = request_inbox(lambda: client, tmp_path, "watch.ack", target=uuid4())
    assert client.fresh.call_count == 1
    assert result.inbox is None and "No retry sent" in result.message
