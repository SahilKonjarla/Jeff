"""Project-scoped inbox requests shared with the CLI; no delivery side effects."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from jeff.application.execution import FreshExecutionCall, FreshExecutionClient
from jeff.application.execution.watch import WatchInbox, WatchOperation
from jeff.application.runtime import ControlFault


@dataclass(frozen=True)
class InboxResult:
    """One correlated daemon reply, or an error with no authoritative inbox facts."""

    message: str
    inbox: WatchInbox | None = None
    daemon_id: UUID | None = None


def request_inbox(
    client: Callable[[], FreshExecutionClient],
    directory: Path,
    operation: WatchOperation,
    *,
    target: UUID | None = None,
    project_id: UUID | None = None,
) -> InboxResult:
    """Send exactly one scoped read, watch registration, or explicit acknowledgement."""
    call = FreshExecutionCall(
        request_id=uuid4(), directory=directory, operation=operation, watch_target=target
    )
    fallback = (
        "Could not read the inbox. Refresh to try again."
        if operation == "watch.pending"
        else "Outcome unconfirmed. No retry sent. Read the inbox before taking another action."
    )
    try:
        reply = client().fresh(call)
    except (ControlFault, OSError):
        return InboxResult(fallback)
    if reply.operation != operation or reply.request_id != call.request_id:
        return InboxResult(fallback)
    if reply.error is not None:
        if reply.error.error.code in {"execution_unconfirmed", "request_outcome_unknown"}:
            return InboxResult(fallback)
        return InboxResult(reply.error.error.message)
    inbox = reply.watch
    if (
        inbox is None
        or reply.identity is None
        or (project_id is not None and inbox.project_id != project_id)
        or (operation == "watch.job" and inbox.watched_job_id != target)
        or (operation == "watch.ack" and inbox.acknowledged_id != target)
    ):
        return InboxResult(fallback)
    if operation == "watch.job":
        message = f"Job watch confirmed. Notification ID: {inbox.notification_id}"
    elif operation == "watch.ack":
        message = f"Acknowledged {inbox.acknowledged_id}."
    else:
        message = f"{len(inbox.notifications)} pending notification(s)."
    return InboxResult(message, inbox, reply.identity)
